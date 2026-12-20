"""Deterministic production-trace sampling and offline judging (plan 2026-11-07, Task 12, non-proxy parts)."""
from __future__ import annotations

import uuid

import pytest

from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er
from context_compiler import eval_traces as et

DAY = "2026-11-08"


def traces(n=300, clients=("codex", "claude_code"), agents=("a1", "a2")):
    return [et.Trace(ref=str(uuid.UUID(int=i + 1)), client=clients[i % len(clients)], agent=agents[(i // 2) % len(agents)], input=f"question {i}",
                     output=f"answer {i}", context=(f"doc {i}",), created_at=i) for i in range(n)]


class CountingReader(et.MemoryTraceReader):
    def __init__(self, ts):
        super().__init__(ts)
        self.reads, self.listed = 0, 0

    def read(self, ref):
        self.reads += 1
        return super().read(ref)

    def candidates(self, since=None, limit=10_000):
        self.listed += 1
        return super().candidates(since, limit)


ALL_OK = {"codex": {"store_content": True}, "claude_code": {"store_content": True}}


def run(reader, store=None, **kw):
    store = store or er.MemoryStore()
    kw.setdefault("judge", ej.StubRubricJudge())
    kw.setdefault("day", DAY)
    kw.setdefault("client_limits", ALL_OK)
    return store, et.sample_and_judge(reader, store, **kw)


def cells(store):
    return [v for v in store.scores.values()]


def test_two_replicas_judge_the_same_traces_whatever_order_they_list_them_in():
    ts = traces()
    a_store, a = run(et.MemoryTraceReader(ts), rate=0.05)
    b_store, b = run(et.MemoryTraceReader(list(reversed(ts))), rate=0.05)
    refs = lambda s: sorted({c["trace_ref"] for c in cells(s)})
    assert refs(a_store) == refs(b_store) and a["selected"] == b["selected"] > 0
    assert a["run_id"] == b["run_id"] and a["run_id"].startswith(f"prod-{DAY}-")


def test_scores_carry_trace_client_and_agent_and_no_production_content_is_persisted():
    store, res = run(et.MemoryTraceReader(traces(40)), rate=0.5)
    assert res["judged"] == res["selected"] > 0
    for c in cells(store):
        assert c["trace_ref"] and c["client"] in ("codex", "claude_code") and c["agent"] in ("a1", "a2")
        assert (c["judge_model"], c["rubric_id"], c["metric"]) == ("stub", "answer_relevancy", "answer_relevancy")
    assert store.datasets == {} and store.outputs == {}, "production prompts and answers are not copied into the eval tables"


def test_the_day_cap_and_one_per_group_floor_hold():
    store, res = run(et.MemoryTraceReader(traces(300)), rate=1.0, day_cap=7)
    assert res["selected"] == 7 and len({c["trace_ref"] for c in cells(store)}) == 7
    store2, res2 = run(et.MemoryTraceReader(traces(300)), rate=0.0)
    groups = {(c["client"], c["agent"]) for c in cells(store2)}
    assert len(groups) == 4 and res2["selected"] == 4, "a rate of zero still judges one trace per client and agent"


def test_a_second_pass_the_same_day_never_judges_a_trace_twice_and_respects_what_was_done():
    ts = traces(300)
    store, first = run(et.MemoryTraceReader(ts), rate=0.05, day_cap=20)
    n = len({c["trace_ref"] for c in cells(store)})
    _s, second = run(et.MemoryTraceReader(ts), store, rate=0.05, day_cap=20)
    assert len({c["trace_ref"] for c in cells(store)}) == n and second["selected"] == 0 and second["judged"] == 0
    store2, _ = run(et.MemoryTraceReader(ts), rate=1.0, day_cap=n + 5)
    _s, more = run(et.MemoryTraceReader(ts), store2, rate=1.0, day_cap=n + 5 + 3)
    assert more["selected"] == 3, "the cap counts what was already judged today"


def test_sealed_reads_nothing_and_unreadable_or_content_off_traces_are_skipped_and_counted():
    reader = CountingReader(traces(40))
    store, res = run(reader, privacy_mode="sealed")
    assert res["status"] == "sealed" and reader.reads == 0 and reader.listed == 0 and cells(store) == []
    ts = traces(40)
    ts[0] = et.Trace(**{**ts[0].__dict__, "protection": "sealed"})
    ts[1] = et.Trace(**{**ts[1].__dict__, "protection": "encrypted"})
    _s, res = run(et.MemoryTraceReader(ts), rate=1.0)
    quiet = sum(1 for t in ts[2:] if t.client == "codex")
    assert res["skipped_no_content"] == 2 and res["selected"] == 38
    store, res = run(et.MemoryTraceReader(traces(40)), rate=1.0, client_limits={"codex": {"store_content": False}, "claude_code": {"store_content": True}})
    assert res["skipped_no_content"] == 20 and {c["client"] for c in cells(store)} == {"claude_code"}, "a client profile keeping no content is not judged"
    assert quiet >= 0


def test_a_live_judge_is_gated_before_anything_is_listed_or_read():
    class Live(ej.StubRubricJudge):
        live = True
        priced = True
        name = "live-judge"

        def __init__(self, policy):
            self.policy = policy

        def estimate_cost(self, n):
            return 0.0

    for pol in (ej.JudgePolicy({}, "standard", {}), ej.JudgePolicy({"eval.judge_content": "on"}, "sealed", {})):
        reader = CountingReader(traces(20))
        with pytest.raises(ej.JudgeRefused):
            run(reader, judge=Live(pol), rate=1.0)
        assert reader.listed == 0 and reader.reads == 0


def test_metrics_that_need_retrieved_chunk_ids_are_not_measurable_for_a_trace_without_them():
    store, res = run(et.MemoryTraceReader(traces(20)), rate=1.0, metrics=("answer_relevancy", "context_recall", "context_precision"))
    by = {}
    for c in cells(store):
        by.setdefault(c["metric"], []).append(c)
    assert all(c["score"] is None and c["unscored_code"] == "not_measurable_no_relevant_ids" for m in ("context_recall", "context_precision") for c in by[m])
    assert all(c["score"] is not None for c in by["answer_relevancy"])


def test_drift_can_read_what_sampling_wrote_through_the_store_columns():
    store, _ = run(et.MemoryTraceReader(traces(60)), rate=1.0, day_cap=60)
    rows = [{"client": c["client"], "agent": c["agent"], "metric": c["metric"], "recent": True, "value": c["score"]} for c in cells(store)]
    res = er.rust("drift", {"rows": rows})
    assert sum(res["rows_per_client"].values()) == 60 and set(res["rows_per_client"]) == {"codex", "claude_code"}


def test_a_missing_client_limit_fails_closed():
    for limits in ({}, None, {"codex": {"store_content": True}}, {"codex": {"store_content": True}, "claude_code": {}},
                   {"codex": {"store_content": "yes"}, "claude_code": {"store_content": True}}):
        store, res = run(et.MemoryTraceReader(traces(40)), rate=1.0, client_limits=limits)
        judged = {c["client"] for c in cells(store)}
        allowed = {c for c, v in (limits or {}).items() if v.get("store_content") is True}
        assert judged <= allowed, (limits, judged)
        assert res["skipped_no_content"] == sum(1 for t in traces(40) if t.client not in allowed)


class Costly(ej.StubRubricJudge):
    live = True
    priced = True
    name = "live-judge"

    def __init__(self, cost=0.004):
        self.cost, self.calls = cost, 0
        self.policy = ej.JudgePolicy({"eval.judge_content": "on"}, "standard", {})

    def estimate_cost(self, n):
        return self.cost

    def score(self, rubric, **kw):
        self.calls += 1
        rep = super().score(rubric, **kw)
        rep.cost_usd, rep.cost_known = self.cost, True
        return rep


def test_the_per_workspace_per_day_dollar_cap_bounds_sampled_judging():
    store = er.MemoryStore()
    j = Costly(0.004)
    _s, first = run(et.MemoryTraceReader(traces(60)), store, judge=j, rate=1.0, day_cap=60, day_budget_usd=0.01)
    assert first["status"] == "capped" and j.calls == 2 and store.production_spend_today(DAY) == pytest.approx(0.008)
    _s, second = run(et.MemoryTraceReader(traces(60)), store, judge=j, rate=1.0, day_cap=60, day_budget_usd=0.01)
    assert store.production_spend_today(DAY) <= 0.01 + 1e-9 and j.calls == 2, "what is left of the day cap cannot pay for another call"
    reader = CountingReader(traces(10))
    _s, none = run(reader, store, judge=j, day_budget_usd=0.008)
    assert none["status"] == "day_cap_reached" and reader.listed == 0 and reader.reads == 0, "nothing is listed or read once the day is used up"


def test_a_zero_cap_switches_sampled_judging_off_and_the_cap_comes_from_the_environment():
    reader = CountingReader(traces(10))
    _s, res = run(reader, day_budget_usd=0)
    assert res["status"] == "day_cap_reached" and reader.listed == 0
    store = er.MemoryStore()
    j = Costly(0.004)
    _s, res = run(et.MemoryTraceReader(traces(60)), store, judge=j, rate=1.0, day_cap=60, env={"CC_EVAL_PROD_DAY_CAP_USD": "0.004"})
    assert j.calls == 1 and store.production_spend_today(DAY) == pytest.approx(0.004)


def test_a_day_cap_of_a_dollar_by_default_does_not_stop_a_free_judge():
    _s, res = run(et.MemoryTraceReader(traces(40)), rate=1.0)
    assert res["status"] == "complete" and res["judged"] == 40
