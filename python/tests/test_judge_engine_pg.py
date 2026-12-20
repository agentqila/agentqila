"""Judges, rules and the spend gate on a scratch Postgres with a stub judge client: no provider, no key, no socket.

The money-safety evidence lives here: the flag is off by default, a cap stops calls BEFORE they are made (rule cap,
workspace cap, kill switch), the stop is audited and pauses the rule, concurrent reservations cannot pass a cap, content
gates make zero calls, and the engine module reaches a provider only through `default_client_factory`.
Needs CC_TEST_POSTGRES_DSN."""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from _judge_world import BODY, NoDb, execs, jworld, make_judge, make_rule, seed_runs
from _e8_world import T0, WS, Db, q, seed_run
from _scratch_pg import requires_postgres


@pytest.fixture(autouse=True)
def _never_the_live_database(monkeypatch):
    monkeypatch.delenv("CC_METRICS_DSN", raising=False)


pytestmark = requires_postgres


def tick(engine, dsn):
    return engine.tick_workspace(Db(dsn), WS)


# ------------------------------------------------------------------------------------------------ the flag and the kill switch

def test_the_flag_is_off_by_default_and_a_tick_then_touches_nothing():
    from context_compiler import instance_settings as _is
    from context_compiler.judge_engine import JudgeEngine, StubJudgeClient
    assert _is.flag_on("CC_JUDGES_RULES", {}) is False and _is.flag_on("CC_JUDGES_KILL", {}) is False
    stub = StubJudgeClient()
    eng = JudgeEngine(lambda: NoDb(), lambda ws: ("standard", True), lambda: "content", environ={}, client_factory=lambda b, c: stub)
    assert eng.tick() == [] and stub.n_calls == 0  # NoDb raises if anything opens a connection


def test_the_engine_reaches_a_provider_only_through_default_client_factory():
    import ast
    import inspect
    from context_compiler import judge_engine as je
    tree = ast.parse(inspect.getsource(je))
    imported = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
    imported |= {(n.module or "").split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not imported & {"urllib", "socket", "http", "requests", "httpx", "aiohttp"}
    names = {a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert "HttpJudge" not in names
    # `build_judge` (the only constructor of a live client) is called in exactly one function
    callers = [f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
               if any(isinstance(c, ast.Call) and getattr(c.func, "attr", "") == "build_judge" for c in ast.walk(f))]
    assert callers == ["default_client_factory"]
    # a stub judge version can never get a live client, whatever the settings say
    stub = je.default_client_factory({"provider": "stub"}, je.EngineContext("ws"))
    assert stub.live is False


def test_end_to_end_runs_are_judged_scored_and_settled_with_the_judge_version():
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        rid = make_rule(dsn, jid, pct=100.0, cap=2.0)
        runs = seed_runs(dsn, 3)
        out = tick(eng, dsn)
        assert out["queued"] == 3 and out["processed"] == 3 and stub.n_calls == 3
        assert [e[2] for e in execs(dsn)] == ["done"] * 3
        rows = q(dsn, "SELECT trace_ref, metric, score, judge_id, judge_version, rule_id, execution_id FROM cc_eval_scores WHERE judge_id IS NOT NULL")
        assert sorted(r[0] for r in rows) == sorted(runs)
        assert all(r[1] == "helpful" and r[2] is not None and r[3] == jid and r[4] == 1 and r[5] == rid and r[6] for r in rows)
        spent = q(dsn, "SELECT SUM(settled_usd), SUM(reserved_usd) FROM cc_judge_spend_day")[0]
        assert abs(spent[0] - 0.03) < 1e-9 and spent[1] == 0  # three stub calls at $0.01, nothing left reserved
        assert abs(q(dsn, "SELECT SUM(cost_usd) FROM cc_judge_executions")[0][0] - 0.03) < 1e-9
        tick(eng, dsn)
        assert stub.n_calls == 3  # a second pass judges nothing again


# ------------------------------------------------------------------------------------------------ caps stop calls

def test_a_rule_cap_stops_calls_before_they_are_made_audits_and_pauses_the_rule():
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(cost_usd=0.04)
    with jworld(stub=stub) as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        rid = make_rule(dsn, jid, cap=0.12)
        seed_runs(dsn, 5)
        out = tick(eng, dsn)
        assert stub.n_calls == 2, "$0.12 cap, ~$0.07 reserved per call (estimate + margin), $0.04 settled per call: two calls, never a third"
        done = execs(dsn, "state = 'done'")
        capped = execs(dsn, "state = 'skipped_budget'")
        # the first refusal is the cap itself; the rest of the batch then meets a rule that is already paused
        assert len(done) == 2 and len(capped) == 3 and {c[3] for c in capped} == {"rule_cap", "rule_paused_cap"}
        assert [c[3] for c in capped].count("rule_cap") == 1
        ev = q(dsn, "SELECT code, rule_id, cap_usd FROM cc_judge_cap_events")
        assert len(ev) == 1 and ev[0][0] == "rule_cap" and ev[0][1] == rid and abs(ev[0][2] - 0.12) < 1e-9
        paused = q(dsn, "SELECT state->>'paused_reason', enabled FROM cc_judge_rules WHERE rule_id = %s", (rid,))[0]
        assert paused == ("cap", True)
        # more traffic after the stop: queued by nothing, judged by nothing
        seed_runs(dsn, 3, ended=T0 - timedelta(seconds=40))
        tick(eng, dsn)
        assert stub.n_calls == 2
        assert q(dsn, "SELECT SUM(settled_usd) FROM cc_judge_spend_day")[0][0] <= 0.12 + 1e-9


def test_the_workspace_cap_stops_calls_across_rules():
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(cost_usd=0.04)
    with jworld(stub=stub, env={"CC_JUDGES_WORKSPACE_CAP_CENTS": "12"}) as (dsn, eng, stub, clock):
        a, b = make_judge(dsn, "alpha"), make_judge(dsn, "beta")
        make_rule(dsn, a, cap=2.0, name="ra")
        make_rule(dsn, b, cap=2.0, name="rb")
        seed_runs(dsn, 4)
        tick(eng, dsn)
        assert stub.n_calls == 2  # $0.12 for the whole workspace, whatever the rules allow
        assert any(e[3] == "workspace_cap" for e in execs(dsn, "state = 'skipped_budget'"))
        assert q(dsn, "SELECT COUNT(*) FROM cc_judge_cap_events WHERE code = 'workspace_cap'")[0][0] >= 1
        assert q(dsn, "SELECT SUM(settled_usd) FROM cc_judge_spend_day")[0][0] <= 0.12 + 1e-9


def test_the_global_kill_switch_means_zero_calls_even_with_queued_work():
    with jworld(env={"CC_JUDGES_KILL": "on"}) as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid)
        seed_runs(dsn, 3)
        out = tick(eng, dsn)
        assert stub.n_calls == 0 and out["queued"] == 0
        assert execs(dsn, "state = 'done'") == []
    # queued while the switch was off, claimed after it went on: skipped, never called
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid)
        seed_runs(dsn, 2)
        import psycopg
        from context_compiler import judge_engine as je
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = eng.context(c, WS)
            je.scan(c, ctx, clock[0])
            jobs = je.claim(c, WS, clock[0], 10)
        assert len(jobs) == 2
        ctx.kill = True
        for j in jobs:
            r = je.process_run_execution(Db(dsn)._pool.connection, ctx, j, lambda b, c: stub, clock[0])
            assert r["state"] == "skipped_kill_switch"
        assert stub.n_calls == 0 and {e[3] for e in execs(dsn)} == {"kill_switch"}


def test_concurrent_reservations_cannot_pass_the_cap():
    from context_compiler import judge_engine as je
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        rid = make_rule(dsn, jid, cap=0.10)
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = eng.context(c, WS)
            rule = je.store.get_rule(c, rid)

        def go(_):
            with psycopg.connect(dsn, autocommit=True) as c:
                return je.reserve(c, ctx, rule, jid, True, True, 0.06, clock[0])["allow"]
        with ThreadPoolExecutor(8) as ex:
            allowed = list(ex.map(go, range(8)))
        assert sum(allowed) == 1  # 0.06 fits once under $0.10, never twice
        assert abs(q(dsn, "SELECT SUM(reserved_usd) FROM cc_judge_spend_day")[0][0] - 0.06) < 1e-9


def test_an_unknown_price_a_per_call_ceiling_and_an_archived_judge_make_no_call():
    from context_compiler.judge_engine import StubJudgeClient
    nop = {**BODY, "provider": "default", "model": ""}  # price comes from Settings > Evaluation; blank here
    with jworld() as (dsn, eng, stub, clock):
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as c:  # blank the prices of the workspace's judge settings
            c.execute("UPDATE cc_eval_judging_settings SET settings = settings - 'judge_price_in' - 'judge_price_out' WHERE workspace_id = %s", (WS,))
        jid = make_judge(dsn, "noprice", body=nop)
        make_rule(dsn, jid)
        seed_runs(dsn, 2)
        tick(eng, dsn)  # with no price the workspace's judging mode is not `content` at all: nothing is even queued
        assert stub.n_calls == 0 and execs(dsn, "state = 'done'") == []
        # and the spend gate refuses an unpriced judge on its own even if a caller got that far
        import psycopg
        from context_compiler import judge_engine as je
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = eng.context(c, WS)
            ctx.mode = "content"
            je.scan(c, ctx, clock[0])
            jobs = je.claim(c, WS, clock[0], 10)
        assert jobs
        for j in jobs:
            assert je.process_run_execution(Db(dsn)._pool.connection, ctx, j, lambda b, c_: stub, clock[0])["state"] == "skipped_no_price"
        assert stub.n_calls == 0
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn, "big", body={**BODY, "price_in_per_mtok": 1e6, "price_out_per_mtok": 1e6})  # ~$500 a call
        make_rule(dsn, jid, cap=1000.0)
        seed_runs(dsn, 2)
        tick(eng, dsn)
        assert stub.n_calls == 0 and {e[3] for e in execs(dsn)} == {"per_call_ceiling"}
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid)
        seed_runs(dsn, 2)
        import psycopg
        from context_compiler import judge_engine as je
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = eng.context(c, WS)
            je.scan(c, ctx, clock[0])
            jobs = je.claim(c, WS, clock[0], 10)
            c.execute("UPDATE cc_judges SET status = 'archived' WHERE judge_id = %s", (jid,))
        for j in jobs:
            assert je.process_run_execution(Db(dsn)._pool.connection, ctx, j, lambda b, c: stub, clock[0])["state"] == "skipped_judge_archived"
        assert stub.n_calls == 0


# ------------------------------------------------------------------------------------------------ the content gate

@pytest.mark.parametrize("kw,state_name", [
    ({"mode": "metadata"}, "skipped_judging_off"),
    ({"mode": "off"}, "skipped_judging_off"),
    ({"store_content": False}, "skipped_no_content"),
    ({"privacy": "sealed"}, "skipped_sealed"),
    ({"client_store": False}, "skipped_no_content"),
])
def test_content_gates_make_zero_calls_and_leave_no_canary(kw, state_name):
    canary = "CANARY-7f3a9c-do-not-store"
    with jworld(**kw) as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid)
        seed_run(dsn, answer=f"The answer is {canary}.", question=f"What is {canary}?")
        # a queued row exists from before the gate flipped; the engine skips it with a code and sends nothing
        import psycopg
        from context_compiler import judge_engine as je
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = eng.context(c, WS)
            ctx.mode = "content" if kw.get("mode") is None else kw["mode"]
            je.scan(c, je.EngineContext(**{**ctx.__dict__, "mode": "content"}), clock[0])
            jobs = je.claim(c, WS, clock[0], 10)
        for j in jobs:
            je.process_run_execution(Db(dsn)._pool.connection, ctx, j, lambda b, c_: stub, clock[0])
        assert stub.n_calls == 0
        assert [e[2] for e in execs(dsn)] and {e[2] for e in execs(dsn)} <= {state_name, "skipped_no_content", "skipped_sealed"}
        for t in ("cc_judge_executions", "cc_judge_spend_day", "cc_judge_cap_events", "cc_judge_rules", "cc_judges", "cc_judge_versions", "cc_eval_scores"):
            dump = json.dumps(q(dsn, f"SELECT t::text FROM {t} t"), default=str)
            assert canary not in dump, t


def test_a_judged_run_with_content_on_leaves_no_canary_in_any_judge_table():
    canary = "CANARY-91be-judged"
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid)
        seed_run(dsn, answer=f"Done. {canary}", question=f"Question about {canary}")
        tick(eng, dsn)
        assert stub.n_calls == 1 and canary in stub.inputs_seen[0]  # the (stub) judge did see the text, in memory
        for t in ("cc_judge_executions", "cc_judge_spend_day", "cc_judge_cap_events", "cc_judge_rules", "cc_judges", "cc_judge_versions", "cc_judge_collections", "cc_eval_scores"):
            assert canary not in json.dumps(q(dsn, f"SELECT t::text FROM {t} t"), default=str), t


# ------------------------------------------------------------------------------------------------ rules and failure modes

def test_sampling_zero_queues_nothing_and_two_rules_for_one_judge_run_it_once():
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid, pct=0.0, name="none")
        seed_runs(dsn, 3)
        assert tick(eng, dsn)["queued"] == 0 and stub.n_calls == 0
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid, name="r1")
        make_rule(dsn, jid, name="r2")
        seed_runs(dsn, 2)
        tick(eng, dsn)
        assert stub.n_calls == 2
        assert len(execs(dsn, "state = 'skipped_duplicate'")) == 2 and len(execs(dsn, "state = 'done'")) == 2


def test_a_transient_judge_error_is_retried_costs_nothing_and_loses_nothing():
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(errors=["http_503"])
    with jworld(stub=stub) as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid)
        seed_runs(dsn, 1)
        tick(eng, dsn)
        e = execs(dsn)
        assert [x[2] for x in e] == ["queued"] and e[0][4] == "http_503" and e[0][5] == 0
        assert q(dsn, "SELECT SUM(reserved_usd), SUM(settled_usd) FROM cc_judge_spend_day")[0] == (0, 0)
        clock[0] += timedelta(seconds=120)
        tick(eng, dsn)
        assert [x[2] for x in execs(dsn)] == ["done"] and stub.n_calls == 2


def test_an_unparseable_reply_is_unscored_with_a_code_never_a_guess():
    from context_compiler.judge_engine import StubJudgeClient
    with jworld(stub=StubJudgeClient(raw="I think it is fine")) as (dsn, eng, stub, clock):
        make_rule(dsn, make_judge(dsn))
        seed_runs(dsn, 1)
        tick(eng, dsn)
        assert [x[2] for x in execs(dsn)] == ["unscored"]
        r = q(dsn, "SELECT score, unscored, unscored_code FROM cc_eval_scores WHERE judge_id IS NOT NULL")[0]
        assert r[0] is None and r[1] is True and r[2]


def test_the_breaker_pauses_a_rule_that_spends_three_times_its_hourly_share():
    from context_compiler import judge_engine as je
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        rid = make_rule(dsn, jid, cap=2.0)
        q(dsn, "INSERT INTO cc_judge_executions (workspace_id, run_id, judge_id, judge_version, rule_id, trigger, state, cost_usd, finished_at) "
               "VALUES (%s, 'x1', %s, 1, %s, 'rule', 'done', 0.30, %s) RETURNING 1", (WS, jid, rid, clock[0] - timedelta(minutes=5)))
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as c:
            assert je.check_breakers(c, eng.context(c, WS), clock[0]) == 1
        assert q(dsn, "SELECT state->>'paused_reason' FROM cc_judge_rules WHERE rule_id = %s", (rid,))[0][0] == "breaker"
        assert q(dsn, "SELECT COUNT(*) FROM cc_judge_cap_events WHERE code = 'breaker'")[0][0] == 1


def test_judge_items_for_a_test_run_obey_the_same_caps_and_gates():
    from context_compiler import judge_engine as je
    from context_compiler.judge_engine import StubJudgeClient
    stub = StubJudgeClient(cost_usd=0.04)
    with jworld(stub=stub) as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        import psycopg
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = eng.context(c, WS)
        items = [{"item_id": f"i{i}", "input": "q", "response": "a"} for i in range(6)]
        out = je.judge_items(Db(dsn)._pool.connection, ctx, jid, 1, items, lambda b, c: stub, clock[0], trigger="test")
        # a test has no rule: the default $2 rule cap applies, and the $5 workspace cap; $0.056 estimates at $0.04 settled
        assert sum(1 for o in out if o["state"] == "done") == stub.n_calls
        assert all(o["state"] == "done" for o in out)  # 6 x $0.04 stays under $2
        assert q(dsn, "SELECT COUNT(*) FROM cc_judge_executions WHERE trigger = 'test'")[0][0] == 6
        assert q(dsn, "SELECT COUNT(*) FROM cc_eval_scores WHERE judge_id IS NOT NULL")[0][0] == 0  # a test writes no production score
        ctx.mode = "metadata"
        n = stub.n_calls
        out = je.judge_items(Db(dsn)._pool.connection, ctx, jid, 1, items[:2], lambda b, c: stub, clock[0], trigger="test")
        assert stub.n_calls == n and all(o["state"] == "skipped_judging_off" for o in out)


# ------------------------------------------------------------------------------------------------ the store

def test_store_versions_are_immutable_hashed_and_the_archive_guard_names_the_rules():
    import psycopg
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        with psycopg.connect(dsn, autocommit=True) as c:
            v = js.get_version(c, jid, 1)
            assert v["state"] == "published" and v["body_hash"] == js.op("hash_version", {"body": v["body"]})["hash"]
            with pytest.raises(psycopg.errors.RaiseException):
                c.execute("UPDATE cc_judge_versions SET body = '{}'::jsonb WHERE judge_id = %s AND version = 1", (jid,))
            with pytest.raises(js.JudgeError) as e:
                js.update_draft(c, jid, 1, BODY, "t")
            assert e.value.code == "version_frozen"
            d = js.new_draft(c, jid, 1, "t")
            assert d["version"] == 2 and d["state"] == "draft"
            make_rule(dsn, jid)
            with pytest.raises(js.JudgeError) as e:
                js.patch_judge(c, jid, js.get_judge(c, jid)["rev"], {"status": "archived"})
            assert e.value.code == "in_use" and e.value.errors
            with pytest.raises(js.JudgeError) as e:
                js.patch_judge(c, jid, 999, {"name": "x"})
            assert e.value.code == "rev_conflict"


def test_builtins_are_seeded_once_read_only_and_forkable():
    import psycopg
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        with psycopg.connect(dsn, autocommit=True) as c:
            n = js.seed_builtins(c)
            assert n >= 10 and js.seed_builtins(c) == 0
            j = js.get_judge(c, "sys:answer_relevancy")
            assert j["scope_kind"] == "system"
            with pytest.raises(js.JudgeError) as e:
                js.new_draft(c, j["judge_id"], 1, "t")
            assert e.value.code == "read_only"
            f = js.fork(c, j["judge_id"], slug="my_relevancy", name="Mine", scope_kind="workspace", scope_id=WS, org_id="org_t", workspace_id=WS,
                        owner="t", actor="t")
            assert f["scope_kind"] == "workspace" and js.get_version(c, f["judge_id"], 1)["state"] == "draft"


def test_a_rule_cannot_be_created_without_a_cap_or_a_published_target_and_enabling_respects_it():
    import psycopg
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        draft = make_judge(dsn, "dr", publish=False)
        with psycopg.connect(dsn, autocommit=True) as c:
            base = {"name": "r", "scope_kind": "workspace", "scope_id": WS, "org_id": "org_t", "workspace_id": WS, "trigger": "run_completed",
                    "sample_pct": 5, "daily_cap_usd": 2.0, "target_kind": "judge", "target_id": draft, "target_version": 1, "filters": {}}
            with pytest.raises(js.JudgeError) as e:
                js.create_rule(c, base, "t")
            assert e.value.code == "bad_target"
            with pytest.raises(js.JudgeError) as e:
                js.create_rule(c, {**base, "daily_cap_usd": 0}, "t")
            assert e.value.code == "invalid_rule"
            with pytest.raises(js.JudgeError) as e:
                js.create_rule(c, {**base, "sample_pct": 60}, "t")  # over the 25% ceiling with no cheap preview
            assert {x["code"] for x in e.value.errors} >= {"sampling_ceiling"}


def test_a_collection_expands_and_a_rule_can_target_it():
    import psycopg
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        a, b = make_judge(dsn, "alpha"), make_judge(dsn, "beta")
        members = [{"kind": "judge", "id": a, "version": 1, "pass_bar": 0.7, "weight": 1.0},
                   {"kind": "judge", "id": b, "version": 1, "pass_bar": 0.5, "weight": 1.0},
                   {"kind": "metric", "id": "json_correctness", "pass_bar": 1.0, "weight": 1.0}]
        with psycopg.connect(dsn, autocommit=True) as c:
            col = js.create_collection(c, name="Support", slug="support", description="", scope_kind="workspace", scope_id=WS, org_id="org_t",
                                       workspace_id=WS, owner="t", members=members, actor="t")
            js.publish_collection(c, col["collection_id"], 1)
            ex = js.expand_collection(c, col["collection_id"], 1)
            assert [j["slug"] for j in ex["judges"]] == ["alpha", "beta"] and ex["free_metrics"][0]["metric"] == "json_correctness"
        make_rule(dsn, col["collection_id"], target_kind="collection", name="coll")
        seed_runs(dsn, 3)
        tick(eng, dsn)
        assert stub.n_calls == 6  # 3 runs x 2 judges; the free metric costs nothing and is not a model call
        assert q(dsn, "SELECT COUNT(DISTINCT collection_id) FROM cc_judge_executions WHERE state = 'done'")[0][0] == 1
        # the pass bar of the member is recorded with each score (alpha 0.7, beta 0.5; a stub score of 4 of 5 is 0.75)
        assert q(dsn, "SELECT metric, bool_and(pass) FROM cc_eval_scores WHERE judge_id IS NOT NULL GROUP BY metric ORDER BY metric") == [("alpha", True), ("beta", True)]


def test_drift_flags_an_injected_ten_point_drop_and_a_stable_judge_is_quiet():
    import psycopg
    from context_compiler import judge_engine as je
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        with psycopg.connect(dsn, autocommit=True) as c:
            for i in range(200):
                score = 0.80 if i < 100 else 0.68
                c.execute("INSERT INTO cc_eval_scores (workspace_id, run_id, item_id, metric, score, unscored, judge_model, judge_provider, rubric_id, rubric_version, dataset_id, "
                          "dataset_version, cost_usd, judge_id, judge_version, created_at) VALUES ('ws_a','prod-x',%s,'helpful',%s,false,'m','stub','helpful',1,'d','v',0,%s,1,%s)",
                          (f"i{i}", score, jid, clock[0] - timedelta(hours=1) + timedelta(seconds=i)))
            alerts = je.drift(c, WS, clock[0])
            assert [a["kind"] for a in alerts] == ["score_shift"] and abs(alerts[0]["delta"] + 0.12) < 1e-9
            c.execute("UPDATE cc_eval_scores SET score = 0.8")
            assert je.drift(c, WS, clock[0]) == []


# ------------------------------------------------------------------------------------------------ review findings (hard stops that must hold)

def test_the_kill_switch_parses_fail_closed():
    from context_compiler import judge_engine as je
    for v in ("on", "1", "true", "y", "t", "enabled", "TRUE!", "yes"):
        assert je.kill_on({"CC_JUDGES_KILL": v}) is True, v
    for v in ("", "off", "0", "false", "no", " Off "):
        assert je.kill_on({"CC_JUDGES_KILL": v}) is False, v
    assert je.kill_on({}) is False  # the default is off


def test_a_switch_flipped_in_the_middle_of_a_batch_stops_the_very_next_call():
    from context_compiler import judge_engine as je
    import psycopg
    with jworld() as (dsn, eng, stub, clock):
        jid = make_judge(dsn)
        make_rule(dsn, jid)
        seed_runs(dsn, 4)
        state = {"kill": False}
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = eng.context(c, WS)
            je.scan(c, ctx, clock[0])
            jobs = je.claim(c, WS, clock[0], 10)
        ctx.live = lambda: (True, state["kill"])
        results = []
        for j in jobs:
            results.append(je.process_run_execution(Db(dsn)._pool.connection, ctx, j, lambda b, c_: stub, clock[0])["state"])
            state["kill"] = True  # someone sets CC_JUDGES_KILL after the first call
        assert stub.n_calls == 1 and results[0] == "done" and set(results[1:]) == {"skipped_kill_switch"}
    with jworld() as (dsn, eng, stub, clock):  # the flag turned off mid-batch is the same
        make_rule(dsn, make_judge(dsn))
        seed_runs(dsn, 2)
        with psycopg.connect(dsn, autocommit=True) as c:
            ctx = eng.context(c, WS)
            je.scan(c, ctx, clock[0])
            jobs = je.claim(c, WS, clock[0], 10)
        ctx.live = lambda: (False, False)
        for j in jobs:
            assert je.process_run_execution(Db(dsn)._pool.connection, ctx, j, lambda b, c_: stub, clock[0])["state"] == "skipped_kill_switch"
        assert stub.n_calls == 0


def test_a_deleted_or_paused_or_disabled_rule_makes_no_call_for_its_queued_work():
    import psycopg
    from context_compiler import judge_engine as je
    from context_compiler import judge_store as js
    for how in ("deleted", "disabled", "paused"):
        with jworld() as (dsn, eng, stub, clock):
            rid = make_rule(dsn, make_judge(dsn))
            seed_runs(dsn, 2)
            with psycopg.connect(dsn, autocommit=True) as c:
                ctx = eng.context(c, WS)
                je.scan(c, ctx, clock[0])
                jobs = je.claim(c, WS, clock[0], 10)
                if how == "deleted":
                    js.delete_rule(c, rid)
                elif how == "disabled":
                    js.set_enabled(c, rid, False, "t")
                else:
                    c.execute("UPDATE cc_judge_rules SET state = '{\"paused_reason\": \"cap\"}'::jsonb WHERE rule_id = %s", (rid,))
            for j in jobs:
                r = je.process_run_execution(Db(dsn)._pool.connection, ctx, j, lambda b, c_: stub, clock[0])
                assert r["state"].startswith("skipped"), (how, r)
            assert stub.n_calls == 0, how


def test_a_crashed_workers_claimed_execution_returns_to_the_queue_and_dies_after_three_tries():
    import psycopg
    from context_compiler import judge_engine as je
    with jworld() as (dsn, eng, stub, clock):
        make_rule(dsn, make_judge(dsn))
        seed_runs(dsn, 1)
        with psycopg.connect(dsn, autocommit=True) as c:
            je.scan(c, eng.context(c, WS), clock[0])
            assert len(je.claim(c, WS, clock[0], 10)) == 1
            assert je.claim(c, WS, clock[0] + timedelta(seconds=60), 10) == []  # still being worked on
            again = je.claim(c, WS, clock[0] + timedelta(seconds=je.CLAIM_VISIBILITY_S + 5), 10)
            assert len(again) == 1 and again[0]["attempts"] == 2
            c.execute("UPDATE cc_judge_executions SET attempts = 3")
            assert je.claim(c, WS, clock[0] + timedelta(seconds=3 * je.CLAIM_VISIBILITY_S), 10) == []
            assert c.execute("SELECT state, error_code FROM cc_judge_executions").fetchone() == ("dead", "abandoned")


def test_a_timeout_counts_against_the_cap_at_the_full_reservation_but_an_http_error_does_not():
    from context_compiler.judge_engine import StubJudgeClient
    for err, spent in (("time_budget", True), ("http_503", False)):
        with jworld(stub=StubJudgeClient(errors=[err])) as (dsn, eng, stub, clock):
            make_rule(dsn, make_judge(dsn))
            seed_runs(dsn, 1)
            tick(eng, dsn)
            booked = q(dsn, "SELECT COALESCE(SUM(settled_usd), 0), COALESCE(SUM(reserved_usd), 0) FROM cc_judge_spend_day")[0]
            assert (booked[0] > 0) is spent and booked[1] == 0, err
            assert q(dsn, "SELECT cost_usd FROM cc_judge_executions")[0][0] == 0  # the log keeps what the provider reported


def test_a_judge_with_a_different_model_than_the_priced_one_needs_its_own_prices():
    from context_compiler import judge_engine as je
    ctx = je.EngineContext("ws", jvalues={"judge_provider": "openai_compatible", "judge_model": "cheap", "judge_price_in": "1", "judge_price_out": "1"})
    assert je._prices({"provider": "default", "model": "cheap"}, ctx) is not None
    assert je._prices({"provider": "default", "model": "expensive"}, ctx) is None  # the cheap model's prices are not its prices
    assert je._prices({"provider": "default", "model": "expensive", "price_in_per_mtok": 15, "price_out_per_mtok": 75}, ctx) == (15.0, 75.0)


def test_the_stub_provider_is_refused_unless_it_is_explicitly_allowed(monkeypatch):
    import psycopg
    from context_compiler import judge_store as js
    with jworld() as (dsn, eng, stub, clock):
        monkeypatch.delenv("CC_JUDGES_ALLOW_STUB")
        assert "stub" not in js.schema()["providers"]
        with psycopg.connect(dsn, autocommit=True) as c:
            with pytest.raises(js.JudgeError) as e:
                js.create_judge(c, name="S", slug="s", description="", scope_kind="workspace", scope_id=WS, org_id="org_t", workspace_id=WS, owner="t", body=BODY, actor="t")
            assert e.value.errors[0]["field"] == "provider"
