"""Async evaluation pipeline (phase E8) on a scratch Postgres (never ccdb) with a fake judge server (never a real
provider): finished runs are queued per coverage mode, gated, reserved, judged and scored; the budget cannot be passed by
racing workers; a judge outage backs off, pauses and loses nothing; metadata mode makes zero judge calls and stores no
content. Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json
import threading
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor

import pytest

from _e8_world import CLIENT, T0, WS, jobs, q, seed_run, world
from _scratch_pg import requires_postgres


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


pytestmark = requires_postgres


def states(dsn):
    return sorted((j[2], j[3]) for j in jobs(dsn))


def test_finished_runs_are_queued_judged_scored_once():
    with world() as (dsn, w, judge, clock):
        ids = [seed_run(dsn, agent=f"a{i}") for i in range(3)]
        seed_run(dsn, ended=T0 - timedelta(seconds=3))  # still moving: not finished yet
        w.tick()
        assert [j[2] for j in jobs(dsn)] == ["done"] * 3
        assert judge.calls == 3
        rows = q(dsn, "SELECT trace_ref, metric, score, client FROM cc_eval_scores WHERE run_id LIKE 'prod-%'")
        assert sorted(r[0] for r in rows) == sorted(ids) and all(r[2] is not None and r[3] == CLIENT for r in rows)
        w.tick()  # a second pass queues and judges nothing again
        assert judge.calls == 3 and len(jobs(dsn)) == 3
        assert q(dsn, "SELECT COUNT(*) FROM cc_eval_outputs")[0][0] == 0  # no content copy is kept


def test_modes_queue_what_they_say():
    with world(coverage={"coverage_mode": "off"}) as (dsn, w, judge, clock):
        seed_run(dsn)
        w.tick()
        assert jobs(dsn) == [] and judge.calls == 0
    with world(coverage={"coverage_mode": "sample", "coverage_sample_rate": "0", "min_per_agent": "0"}) as (dsn, w, judge, clock):
        ok, bad = seed_run(dsn), seed_run(dsn, failed=True)
        w.tick()
        assert [(j[0], j[2]) for j in jobs(dsn)] == [(bad, "done")]  # only the failed run (always_include_failed)
        assert ok not in [j[0] for j in jobs(dsn)]
    with world(coverage={"coverage_mode": "sample", "coverage_sample_rate": "100"}) as (dsn, w, judge, clock):
        for _ in range(4):
            seed_run(dsn)
        w.tick()
        assert len(jobs(dsn)) == 4


def test_metadata_mode_makes_zero_judge_calls_and_stores_no_content():
    with world(judging={"evaluation_judging": "metadata"}) as (dsn, w, judge, clock):
        rid = seed_run(dsn)
        q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, created_at, next_attempt_at) VALUES (%s,%s,'answer_relevancy',%s,%s) RETURNING 1",
          (WS, rid, T0 - timedelta(seconds=30), T0 - timedelta(seconds=30)))
        w.tick()
        assert [(j[2], j[3]) for j in jobs(dsn)][0][0] == "skipped_metadata"  # the old backlog is skipped, recorded
        assert len(jobs(dsn)) == 1  # nothing new was queued either
        assert judge.calls == 0
        for table in ("cc_eval_runs", "cc_eval_outputs", "cc_eval_scores", "cc_eval_datasets"):
            assert q(dsn, f"SELECT COUNT(*) FROM {table}")[0][0] == 0
    with world(judging={"evaluation_judging": "off"}) as (dsn, w, judge, clock):
        seed_run(dsn)
        w.tick()
        assert judge.calls == 0 and jobs(dsn) == []


@pytest.mark.parametrize("kw,state_name", [
    ({"privacy": "sealed"}, "skipped_sealed"),
    ({"privacy": "encrypted"}, "skipped_encrypted"),
    ({"protection": "encrypted"}, "skipped_no_content"),
    ({"client": "someone-else"}, "skipped_no_content"),
])
def test_privacy_gates_skip_before_any_call(kw, state_name):
    with world() as (dsn, w, judge, clock):
        seed_run(dsn, **kw)
        w.tick()
        assert [j[2] for j in jobs(dsn)] == [state_name]
        assert judge.calls == 0
        assert q(dsn, "SELECT COALESCE(SUM(charge_usd), 0) FROM cc_eval_jobs")[0][0] == 0


def test_client_profile_without_content_storage_is_skipped():
    with world(client_store=False) as (dsn, w, judge, clock):
        seed_run(dsn)
        w.tick()
        assert [j[2] for j in jobs(dsn)] == ["skipped_no_content"] and judge.calls == 0


def test_missing_evidence_is_not_measurable_and_costs_nothing():
    with world(coverage={"coverage_metrics": "faithfulness,plan_adherence,context_relevance"}) as (dsn, w, judge, clock):
        seed_run(dsn)  # an answer, no retrieved context, no plan
        w.tick()
        got = {(j[1], j[2], j[3]) for j in jobs(dsn)}
        assert got == {("faithfulness", "skipped_not_measurable", "not_measurable_no_context"),
                       ("context_relevance", "skipped_not_measurable", "not_measurable_no_context"),
                       ("plan_adherence", "skipped_not_measurable", "not_measurable_no_plan")}
        assert judge.calls == 0 and q(dsn, "SELECT COALESCE(SUM(charge_usd), 0) FROM cc_eval_jobs")[0][0] == 0


def test_too_large_is_skipped_never_billed_at_the_long_tier():
    with world(coverage={"coverage_metrics": "context_relevance"}) as (dsn, w, judge, clock):
        seed_run(dsn, context=["x" * 20_000] * 31)  # 30 chunks of 20,000 characters is about 200K prompt tokens
        w.tick()
        j = jobs(dsn)[0]
        assert j[2] == "skipped_too_large" and j[3].startswith("too_large") and judge.calls == 0 and j[5] == 0
    with world(coverage={"coverage_metrics": "context_relevance"}) as (dsn, w, judge, clock):
        seed_run(dsn, context=["a short passage"] * 3)
        w.tick()
        assert jobs(dsn)[0][2] == "done" and judge.calls == 1


def test_scrubbed_before_it_leaves():
    with world() as (dsn, w, judge, clock):
        seed_run(dsn, question="mail me at jane.doe@example.com", answer="token sk-ant-api03-" + "Z" * 40)
        w.tick()
        sent = " ".join(judge.prompts)
        assert "jane.doe@example.com" not in sent and "sk-ant-api03-" not in sent


def test_budget_never_passed_by_concurrent_workers():
    ceiling = 0.25  # one reservation is about $0.09: at most two can be held at once
    with world(coverage={"budget_daily_usd": str(ceiling), "worker_concurrency": "16"}) as (dsn, w, judge, clock):
        for _ in range(16):
            seed_run(dsn)
        w.tick()
        done = [j for j in jobs(dsn) if j[2] == "done"]
        skipped = [j for j in jobs(dsn) if j[2] == "skipped_budget"]
        assert len(done) + len(skipped) == 16 and skipped and done
        assert judge.calls == len(done)
        assert sum(j[5] for j in jobs(dsn)) <= ceiling + 1e-9
        assert q(dsn, "SELECT COALESCE(SUM(spend_usd), 0) FROM cc_eval_runs")[0][0] <= ceiling + 1e-9
        assert all("daily spend ceiling of $0.25" in j[3] for j in skipped)


def test_reserve_race_n_threads_near_the_limit():
    from context_compiler import eval_pipeline as ep
    import psycopg
    with world() as (dsn, w, judge, clock):
        ids = []
        for i in range(24):
            rid = seed_run(dsn)
            ids.append(q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, state) VALUES (%s,%s,'answer_relevancy','claimed') RETURNING job_id",
                         (WS, rid))[0][0])
        gate, results = threading.Barrier(24), []

        def go(job_id):
            with psycopg.connect(dsn) as c:  # a normal transaction, like the dashboard pool
                gate.wait()
                ok, why = ep.reserve(c, WS, job_id, 0.1, (0.5, None), T0)
                c.commit()
                return ok, why
        with ThreadPoolExecutor(24) as ex:
            results = list(ex.map(go, ids))
        assert sum(1 for ok, _ in results if ok) == 5 and {why for ok, why in results if not ok} == {"daily"}
        assert abs(q(dsn, "SELECT SUM(charge_usd) FROM cc_eval_jobs")[0][0] - 0.5) < 1e-9
        with psycopg.connect(dsn, autocommit=True) as c:  # the monthly ceiling holds too, on a new day
            nxt = T0 + timedelta(days=1)
            fresh = q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, state) VALUES (%s,'r-fresh','answer_relevancy','claimed') RETURNING job_id", (WS,))[0][0]
            ok, why = ep.reserve(c, WS, fresh, 0.1, (0.5, 0.55), nxt)
            assert (ok, why) == (False, "monthly")


def test_day_boundary_is_utc():
    from context_compiler import eval_pipeline as ep
    import psycopg
    from datetime import datetime, timezone
    with world() as (dsn, w, judge, clock):
        a = q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, state) VALUES (%s,'r1','answer_relevancy','claimed') RETURNING job_id", (WS,))[0][0]
        b = q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, state) VALUES (%s,'r2','answer_relevancy','claimed') RETURNING job_id", (WS,))[0][0]
        c = q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, state) VALUES (%s,'r3','answer_relevancy','claimed') RETURNING job_id", (WS,))[0][0]
        late = datetime(2026, 11, 19, 23, 59, 30, tzinfo=timezone.utc)
        early = datetime(2026, 11, 20, 0, 0, 30, tzinfo=timezone.utc)
        with psycopg.connect(dsn, autocommit=True) as conn:
            assert ep.reserve(conn, WS, a, 0.1, (0.1, None), late)[0] is True
            assert ep.reserve(conn, WS, b, 0.1, (0.1, None), late)[0] is False  # same UTC day: the ceiling is used
            assert ep.reserve(conn, WS, c, 0.1, (0.1, None), early)[0] is True  # a new UTC day


def test_claim_is_exclusive_and_a_lost_claim_comes_back():
    from context_compiler import eval_pipeline as ep
    import psycopg
    with world() as (dsn, w, judge, clock):
        for i in range(10):
            q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, created_at, next_attempt_at) VALUES (%s,%s,'answer_relevancy',%s,%s) RETURNING 1",
              (WS, f"r{i}", T0, T0))
        got = []

        def grab():
            with psycopg.connect(dsn) as c:
                r = ep.claim(c, WS, T0, 10, visibility_s=180)
                c.commit()
                return [j["job_id"] for j in r]
        with ThreadPoolExecutor(4) as ex:
            for r in ex.map(lambda _: grab(), range(4)):
                got += r
        assert len(got) == 10 and len(set(got)) == 10  # SKIP LOCKED: no job twice
        with psycopg.connect(dsn, autocommit=True) as c:
            assert ep.claim(c, WS, T0 + timedelta(seconds=60), 10, visibility_s=180) == []  # still within the timeout
            again = ep.claim(c, WS, T0 + timedelta(seconds=200), 10, visibility_s=180)  # the worker died: claimable again
            assert len(again) == 10 and all(j["attempts"] == 2 for j in again)


def test_judge_outage_backs_off_pauses_and_loses_nothing():
    from context_compiler import eval_pipeline_workers as epw
    from context_compiler import eval_judging as ejs, eval_coverage as ecov
    import psycopg
    with world(coverage={"worker_concurrency": "1", "queue_max_age_s": "86400"}) as (dsn, w, judge, clock):
        judge.mode = "down"
        ids = [seed_run(dsn) for _ in range(4)]
        w.tick()
        js = jobs(dsn)
        assert all(j[2] in ("queued", "claimed") or j[2] == "queued" for j in js)
        assert q(dsn, "SELECT COUNT(*) FROM cc_eval_scores")[0][0] == 0  # nothing half-written
        assert q(dsn, "SELECT COALESCE(SUM(charge_usd), 0) FROM cc_eval_jobs")[0][0] == 0  # an outage charges nothing
        assert any(j[4] == 1 and j[3] == "http_503" for j in js)
        with psycopg.connect(dsn, autocommit=True) as c:
            values = ecov.values_of(ecov.resolve(ejs.load_row(c, WS)["settings"], {}))
            st = epw.status(c, WS, values=values, effective={"mode": "content", "reasons": []}, now=clock[0], local=w.local_state())
        assert st["pause_reason"].startswith("Judge outage: http_503 (3 in a row)") and st["workers"]["paused"] is True
        calls_before = judge.calls
        w.tick()  # paused: no calls while the pause lasts
        assert judge.calls == calls_before
        judge.mode = "ok"
        clock[0] = T0 + timedelta(hours=1)  # the pause and every backoff are over
        w.tick()
        assert sorted(j[2] for j in jobs(dsn)) == ["done"] * 4  # nothing lost
        assert q(dsn, "SELECT COUNT(*) FROM cc_eval_scores WHERE run_id LIKE 'prod-%'")[0][0] == 4
        assert {r[0] for r in q(dsn, "SELECT trace_ref FROM cc_eval_scores")} == set(ids)  # scored once each: no double charge


def test_attempts_run_out_then_dead_letter_then_admin_retry():
    from context_compiler import eval_pipeline_workers as epw
    import psycopg
    with world(coverage={"worker_concurrency": "1", "queue_max_age_s": "86400"}) as (dsn, w, judge, clock):
        judge.mode = "down"
        rid = seed_run(dsn)
        w.tick()  # the first pass at T0 queues the run; later passes run on later hours
        for i in range(8):
            clock[0] = T0 + timedelta(hours=3 * (i + 1))
            w.tick()
        j = jobs(dsn, rid)[0]
        assert j[2] == "dead" and j[4] == 5
        judge.mode = "ok"
        with psycopg.connect(dsn, autocommit=True) as c:
            assert epw.retry_failed(c, WS, clock[0]) == 1
        clock[0] += timedelta(minutes=5)
        w.tick()
        assert jobs(dsn, rid)[0][2] == "done"


def test_backpressure_skips_old_low_priority_with_a_reason_and_off_skips_the_queue():
    from context_compiler import eval_pipeline as ep
    import psycopg
    with world() as (dsn, w, judge, clock):
        old = T0 - timedelta(hours=2)
        for i, prio in enumerate((3, 1, 1)):
            q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, priority, created_at, next_attempt_at) VALUES (%s,%s,'answer_relevancy',%s,%s,%s) RETURNING 1",
              (WS, f"old{i}", prio, old, T0 + timedelta(days=1)))  # not due: only backpressure acts on them
        w.tick()
        s = {j[0]: (j[2], j[3]) for j in jobs(dsn)}
        assert s["old0"][0] == "queued"
        assert s["old1"][0] == s["old2"][0] == "skipped_backpressure" and "Waited longer than 900 s" in s["old1"][1]
    with world(coverage={"coverage_mode": "off"}) as (dsn, w, judge, clock):
        for i in range(3):
            q(dsn, "INSERT INTO cc_eval_jobs (workspace_id, run_id, metric, created_at) VALUES (%s,%s,'answer_relevancy',%s) RETURNING 1", (WS, f"q{i}", T0))
        w.tick()
        assert [j[2] for j in jobs(dsn)] == ["skipped_coverage_off"] * 3 and judge.calls == 0  # recorded, never dropped


def test_status_counts_reasons_spend_and_time_to_score():
    from context_compiler import eval_pipeline_workers as epw
    from context_compiler import eval_judging as ejs, eval_coverage as ecov
    import psycopg
    with world(coverage={"budget_daily_usd": "0.15", "worker_concurrency": "8"}) as (dsn, w, judge, clock):
        for _ in range(6):
            seed_run(dsn)
        seed_run(dsn, privacy="sealed")
        clock[0] = T0 + timedelta(seconds=30)
        w.tick()
        with psycopg.connect(dsn, autocommit=True) as c:
            values = ecov.values_of(ecov.resolve(ejs.load_row(c, WS)["settings"], {}))
            st = epw.status(c, WS, values=values, effective={"mode": "content", "reasons": []}, now=clock[0], local=w.local_state())
        assert st["counts_24h"]["done"] >= 1 and st["counts_24h"]["skipped_budget"] >= 1
        assert st["counts_24h"]["skipped_by_state"]["skipped_sealed"] == 1
        assert any(r["state"] == "skipped_budget" for r in st["reasons_24h"])
        assert 0 < st["spend"]["today_usd"] <= 0.15 and st["spend"]["daily_cap_usd"] == 0.15 and st["spend"]["day_basis"] == "UTC"
        assert st["time_to_score_s"]["n"] >= 1 and 100 < st["time_to_score_s"]["p50"] < 200  # run ended 2 min before; scored at +30 s
        assert st["queue"]["depth"] == 0
        json.dumps(st)


def test_plan_adherence_reads_the_opt_in_plan_and_tool_calls():
    with world(coverage={"coverage_metrics": "plan_adherence"}) as (dsn, w, judge, clock):
        planned = seed_run(dsn, plan="1. read the log; 2. fix the bug", tools=("Read", "Edit"))
        no_tools = seed_run(dsn, plan="1. read the log")
        w.tick()
        got = {j[0]: (j[2], j[3]) for j in jobs(dsn)}
        assert got[planned] == ("done", "") and got[no_tools] == ("skipped_not_measurable", "not_measurable_no_tool_calls")
        assert judge.calls == 1 and "read the log" in judge.prompts[0]
