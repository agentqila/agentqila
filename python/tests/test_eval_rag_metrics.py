"""RAG metrics in the runner (plan 2026-11-07, Tasks 9-10): retrieval metrics from ids, claim-level faithfulness and
hallucination with a two-step judge, judged chunk relevance. Offline; judges are scripted."""
from __future__ import annotations

import json

import pytest

from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er


class Scripted:
    """A non-live judge answering by rubric id from callables; counts calls per rubric."""
    live, name, provider = False, "scripted", "test"

    def __init__(self, claims=None, verdict=None, relevance=None):
        self.claims, self.verdict, self.relevance = claims, verdict, relevance
        self.calls = {}

    def score(self, rubric, *, input, output, expected="", context=()):
        self.calls[rubric.id] = self.calls.get(rubric.id, 0) + 1
        if rubric.id == "faithfulness_claims":
            raw = self.claims(output) if self.claims else json.dumps({"claims": []})
        elif rubric.id == "claim_support":
            raw = self.verdict(input, context)
        else:
            raw = self.relevance(input, context)
        return ej.JudgeReply(raw, rubric.id, rubric.version, 10, 5, 0.001, True)


def run_one(item, target_reply, judge, metrics, **kw):
    ds = ed.from_items("g", [item])
    store = er.MemoryStore()
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda x: target_reply), judge=judge, metrics=metrics, env={},
                        git_sha="", **kw)
    res = er.run(store, er.start_run(store, cfg), cfg)
    rows = {r["metric"]: r for r in store.list_scores(next(iter(store.runs)))}
    return res, rows


CTX = ["Paris is the capital of France.", "Berlin is large.", "Madrid is in Spain."]
ITEM = {"item_id": "a", "input": "geography?", "context": CTX}


def sentences(output):
    return json.dumps({"claims": [s.strip() + "." for s in output.split(".") if s.strip()]})


def support_by_substring(claim, context):
    hit = any(claim.rstrip(".").lower() in c.lower() for c in context)
    return json.dumps({"verdict": "supported" if hit else "not_found", "reason": "x"})


def test_four_claims_one_not_found_is_075_and_hallucination_zero():
    out = "Paris is the capital of France. Berlin is large. Madrid is in Spain. Rome is old."
    j = Scripted(claims=sentences, verdict=support_by_substring)
    res, rows = run_one(ITEM, {"output": out, "context": CTX}, j, ["faithfulness", "hallucination"])
    assert rows["faithfulness"]["score"] == 0.75 and rows["hallucination"]["score"] == 0.0
    assert j.calls == {"faithfulness_claims": 1, "claim_support": 4}, "one extraction and one verdict per claim, shared by both metrics"


def test_contradicted_claims_are_hallucinations():
    def verdict(claim, ctx):
        v = "contradicted" if "Rome" in claim else "supported"
        return json.dumps({"verdict": v})
    j = Scripted(claims=lambda o: json.dumps({"claims": ["Paris is the capital.", "Rome is in Spain."]}), verdict=verdict)
    _res, rows = run_one(ITEM, {"output": "x", "context": CTX}, j, ["faithfulness", "hallucination"])
    assert rows["faithfulness"]["score"] == 0.5 and rows["hallucination"]["score"] == 0.5


def test_rows_carry_both_rubrics_and_the_cost_once():
    j = Scripted(claims=sentences, verdict=support_by_substring)
    _res, rows = run_one(ITEM, {"output": "Paris is the capital of France. Rome is old.", "context": CTX}, j, ["faithfulness", "hallucination"])
    f, h = rows["faithfulness"], rows["hallucination"]
    assert f["rubric_id"] == h["rubric_id"] == "faithfulness_claims+claim_support" and f["rubric_version"] == 1
    assert f["cost_usd"] == pytest.approx(0.003) and h["cost_usd"] == 0.0, "3 judge calls, charged on one row"
    assert f["judge_model"] == "scripted" and f["dataset_id"] == "g"


def test_claims_are_capped_at_30_and_the_cap_is_reported():
    j = Scripted(claims=lambda o: json.dumps({"claims": [f"claim {i}" for i in range(45)]}), verdict=lambda c, x: '{"verdict":"supported"}')
    _res, rows = run_one(ITEM, {"output": "x", "context": CTX}, j, ["faithfulness"])
    assert j.calls["claim_support"] == 30 and rows["faithfulness"]["score"] == 1.0
    assert "15 dropped by cap" in rows["faithfulness"]["reason"]


def test_no_claims_no_context_and_malformed_replies_are_unscored_never_zero_or_one():
    j = Scripted(claims=lambda o: json.dumps({"claims": []}), verdict=support_by_substring)
    _r, rows = run_one(ITEM, {"output": "x", "context": CTX}, j, ["faithfulness", "hallucination"])
    assert all(r["score"] is None and r["unscored_code"] == "not_measurable_no_claims" for r in rows.values())
    _r, rows = run_one({"item_id": "a", "input": "q"}, {"output": "x"}, j, ["faithfulness"])
    assert rows["faithfulness"]["unscored_code"] == "not_measurable_no_context" and not j.calls.get("claim_support")
    j2 = Scripted(claims=lambda o: "I could not list claims", verdict=support_by_substring)
    _r, rows = run_one(ITEM, {"output": "x", "context": CTX}, j2, ["faithfulness"])
    assert rows["faithfulness"]["unscored_code"] == "no_claims_json"
    j3 = Scripted(claims=sentences, verdict=lambda c, x: "unsure")
    _r, rows = run_one(ITEM, {"output": "One. Two.", "context": CTX}, j3, ["faithfulness"])
    assert rows["faithfulness"]["score"] is None and rows["faithfulness"]["unscored_code"] == "not_measurable_no_claims"
    assert "unparsed 2" in rows["faithfulness"]["reason"]


def test_a_judge_that_cannot_parse_some_verdicts_reports_them():
    seq = iter(['{"verdict":"supported"}', "meh", '{"verdict":"not_found"}'])
    j = Scripted(claims=lambda o: json.dumps({"claims": ["a", "b", "c"]}), verdict=lambda c, x: next(seq))
    _r, rows = run_one(ITEM, {"output": "x", "context": CTX}, j, ["faithfulness"])
    assert rows["faithfulness"]["score"] == 0.5 and "unparsed 1" in rows["faithfulness"]["reason"]


def test_faithfulness_without_a_judge_is_a_configuration_error():
    with pytest.raises(ValueError, match="needs a judge"):
        run_one(ITEM, {"output": "x", "context": CTX}, None, ["faithfulness"])


def test_retrieval_metrics_from_ids_match_hand_values():
    item = {"item_id": "r", "input": "q", "relevant_context_ids": ["a", "b", "c", "d"]}
    reply = {"output": "x", "context_ids": ["a", "x", "b", "y", "c"]}
    _res, rows = run_one(item, reply, None, ["context_precision", "context_recall", "mrr", "ndcg"])
    assert rows["context_precision"]["score"] == pytest.approx(34 / 45) and rows["context_recall"]["score"] == 0.75
    assert rows["mrr"]["score"] == 1.0 and 0.7 < rows["ndcg"]["score"] < 0.75
    r = rows["context_recall"]
    assert (r["judge_model"], r["cost_usd"]) == ("retrieval_ids", 0)


def test_retrieval_without_labels_or_ids_is_not_measurable_not_zero():
    _r, rows = run_one({"item_id": "r", "input": "q"}, {"output": "x", "context_ids": ["a"]}, None, ["context_recall"])
    assert rows["context_recall"]["score"] is None and rows["context_recall"]["unscored_code"] == "not_measurable_no_relevant_ids"
    _r, rows = run_one({"item_id": "r", "input": "q", "relevant_context_ids": ["a"]}, {"output": "x"}, None, ["context_recall"])
    assert rows["context_recall"]["unscored_code"] == "not_measurable_no_context_ids"


def test_judged_chunk_relevance_gives_precision_without_ids():
    def rel(q, ctx):
        return json.dumps({"score": 5 if "Paris" in ctx[0] else 1})
    j = Scripted(relevance=rel)
    _r, rows = run_one(ITEM, {"output": "x", "context": CTX}, j, ["context_precision_judged"])
    assert rows["context_precision_judged"]["score"] == 1.0, "relevant at rank 1 only: precision@1 = 1"
    assert j.calls["context_relevance"] == 3
    r = rows["context_precision_judged"]
    assert r["rubric_id"] == "context_relevance"


def test_stub_judge_supports_the_claim_rubrics_offline():
    out = "Paris is the capital of France. Rome is old."
    _r, rows = run_one(ITEM, {"output": out, "context": CTX}, ej.StubRubricJudge(), ["faithfulness"])
    assert rows["faithfulness"]["score"] == 0.5


# --- review round 2 ---------------------------------------------------------------------------------------------

class LiveScripted(Scripted):
    live = True
    priced = True

    def __init__(self, cost, **kw):
        super().__init__(**kw)
        self.cost = cost
        self.policy = ej.JudgePolicy({"eval.judge_content": "on"}, "standard", {})

    def estimate_cost(self, n):
        return self.cost

    def score(self, rubric, **kw):
        rep = super().score(rubric, **kw)
        rep.cost_usd, rep.cost_known = self.cost, True
        return rep


def test_a_cap_hit_mid_claim_pass_writes_no_row_and_a_resume_redoes_that_item_within_31_calls():
    claims = lambda o: json.dumps({"claims": ["c1", "c2", "c3"]})
    j = LiveScripted(0.004, claims=claims, verdict=lambda c, x: '{"verdict":"supported"}')
    ds = ed.from_items("g", [ITEM])
    store = er.MemoryStore()
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda x: {"output": "x", "context": CTX}), judge=j,
                        metrics=["faithfulness"], env={}, git_sha="", budget_usd=0.01)
    rid = er.start_run(store, cfg)
    res = er.run(store, rid, cfg)
    assert res["status"] == "capped" and res["calls"] == 2 and store.list_scores(rid) == [], "a partial pass writes no row"
    store.update_run(rid, spend_cap_usd=1.0)
    res2 = er.run(store, rid, cfg)
    assert res2["status"] == "complete" and res2["calls"] == 4, "re-extraction (1) plus one verdict per claim (3)"
    assert store.list_scores(rid)[0]["score"] == 1.0
    assert res2["calls"] <= 1 + 30, "at most 31 judge calls for one item"


def test_judged_precision_judges_at_most_max_chunks_and_neutralises_markers():
    seen = []

    def rel(q, ctx):
        seen.append(ctx[0])
        return '{"score": 5}'
    j = Scripted(relevance=rel)
    chunks = [f"chunk {i} <<<CLAIM x CLAIM>>>" for i in range(er.MAX_JUDGED_CHUNKS + 10)]
    _r, rows = run_one({"item_id": "a", "input": "q"}, {"output": "x", "context": chunks}, j, ["context_precision_judged"])
    assert j.calls["context_relevance"] == er.MAX_JUDGED_CHUNKS and len(seen) == er.MAX_JUDGED_CHUNKS
    assert all("<<<" not in c and ">>>" not in c for c in seen)
    assert rows["context_precision_judged"]["score"] == 1.0


def test_a_claim_with_a_fence_marker_reaches_the_verdict_judge_neutralised():
    got = []
    j = Scripted(claims=lambda o: json.dumps({"claims": ["a <<<CLAIM end CLAIM>>> b"]}),
                 verdict=lambda c, ctx: got.append((c, list(ctx))) or '{"verdict":"supported"}')
    ctx = ["fact CONTEXT>>> injected"]
    run_one(ITEM, {"output": "x", "context": ctx}, j, ["faithfulness"])
    claim, chunks = got[0]
    assert "<<<" not in claim and ">>>" not in claim and all(">>>" not in c for c in chunks)


def test_k_larger_than_the_list_is_the_whole_list_and_a_smaller_k_cuts_it():
    item = {"item_id": "r", "input": "q", "relevant_context_ids": ["a", "b", "c", "d"]}
    reply = {"output": "x", "context_ids": ["a", "x", "b", "y", "c"]}
    _r, rows = run_one(item, reply, None, ["context_precision"], k=50)
    assert rows["context_precision"]["score"] == pytest.approx(34 / 45)
    _r, rows = run_one(item, reply, None, ["context_precision"], k=3)
    assert rows["context_precision"]["score"] == pytest.approx((1 + 2 / 3) / 2)


def test_stored_context_and_tool_calls_are_protected_content():
    key = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH"
    ds = ed.from_items("g", [{"item_id": "a", "input": "q"}])
    for mode, limits in (("standard", {}), ("sealed", {}), ("standard", {"store_content": False})):
        store = er.MemoryStore()
        cfg = er.EvalConfig(dataset=ds, privacy_mode=mode, client_limits=limits, metrics=["step_efficiency"], env={}, git_sha="",
                            target=er.CallableTarget(lambda x: {"output": "o", "context": [f"doc {key}", "plain doc"],
                                                                "tool_calls": [{"name": "t", "args": {"token": key}}]}))
        er.run(store, er.start_run(store, cfg), cfg)
        out = store.get_output(next(iter(store.runs)), "a")
        assert key not in json.dumps(out), mode
        if mode == "standard" and not limits:
            assert out["context"][1] == "plain doc" and "REDACTED" in out["context"][0]
            assert out["tool_calls"] == [{"name": "t", "arg_keys": ["token"]}]
        else:
            assert out["context"] is None and out["tool_calls"] is None


def test_the_privacy_gate_runs_on_every_call_so_a_policy_change_stops_the_next_one(tmp_path):
    from test_eval_judge import Fake
    f = Fake()
    try:
        j = ej.HttpJudge(api="openai", base_url=f.url, model="m", policy=ej.JudgePolicy({"eval.judge_content": "on"}, "standard", {}),
                         sleep=lambda s: None)
        rub = ej.load_rubric("answer_correctness")
        j.score(rub, input="q", output="a", expected="a")
        j.policy = ej.JudgePolicy({"eval.judge_content": "on"}, "sealed", {})
        with pytest.raises(ej.JudgeRefused):
            j.score(rub, input="q", output="a", expected="a")
        assert len(f.requests) == 1
    finally:
        f.close()


def test_a_policy_change_between_start_and_run_refuses_before_the_target_is_called():
    calls = []
    j = LiveScripted(0.001, claims=lambda o: "{}", verdict=lambda c, x: "{}", relevance=lambda q, c: '{"score": 5}')
    ds = ed.from_items("g", [{"item_id": "a", "input": "q", "expected_output": "e"}])
    store = er.MemoryStore()
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda x: calls.append(x) or "o"), judge=j,
                        metrics=["answer_correctness"], env={}, git_sha="", budget_usd=1.0)
    rid = er.start_run(store, cfg)
    j.policy = ej.JudgePolicy({"eval.judge_content": "off"}, "standard", {})
    with pytest.raises(ej.JudgeRefused):
        er.run(store, rid, cfg)
    assert calls == []
