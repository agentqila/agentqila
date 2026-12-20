import os
import uuid

import pytest

from context_compiler.dashboard.server import overall_score, run_prompt_scores

POSTGRES_DSN = os.environ.get("CC_TEST_POSTGRES_DSN", "")  # test-only: never the product database variable
requires_postgres = pytest.mark.skipif(not POSTGRES_DSN, reason="CC_TEST_POSTGRES_DSN not set")


def test_overall_ignores_unavailable_dimensions():
    assert overall_score({"a": {"score": 80}, "b": {"score": None}, "c": {"score": 60}}) == 70
    assert overall_score({"a": {"score": None}}) is None


def test_run_prompt_scores_per_kind_mean_and_lowest_version():
    rows = [
        # run r1: system has one version (mean of 80, 70 = 75); user has two versions (90 and 50 -> lowest 50)
        ("r1", "system", "s1", 80), ("r1", "system", "s1", 70),
        ("r1", "user", "u1", 90), ("r1", "user", "u2", 60), ("r1", "user", "u2", 40),
        ("r2", "domain", "d1", 64),
    ]
    out = run_prompt_scores(rows)
    assert out["r1"] == {"prompt_scores": {"system": 75, "domain": None, "user": 50}, "prompt_min_score": 50}
    assert out["r2"] == {"prompt_scores": {"system": None, "domain": 64, "user": None}, "prompt_min_score": 64}
    assert run_prompt_scores([]) == {}


def test_run_prompt_scores_ignores_null_scores():
    out = run_prompt_scores([("r", "system", "s", None), ("r", "system", "s", 81)])
    assert out["r"]["prompt_scores"]["system"] == 81


@requires_postgres
def test_prompt_scores_for_a_run():
    import json
    from context_compiler._core import prompt_version
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.prompt_scoring.store import PromptStore

    store = PromptStore(PostgresSink(POSTGRES_DSN)._pool)
    span = str(uuid.uuid4())
    s = json.loads(prompt_version("system", "sys " + uuid.uuid4().hex))
    store.record_usage(span, "conv", "agent", {"system": s})
    store.save_scores(s["hash"], [{"dimension": "cost_cache", "score": 80, "findings": []},
                                  {"dimension": "clarity", "score": 60, "findings": [{"kind": "vague"}]}], "m")
    store.record_ask_first({"span_id": span, "conversation_id": "conv", "mode": "shadow", "action": "asked",
                            "p_ambiguous": 0.7, "clarity": 40, "questions": ["which file?"]})
    out = _DashboardDB(POSTGRES_DSN).query_prompt_scores(span)
    sys_ = out["prompts"]["system"]
    assert sys_["hash"] == s["hash"] and sys_["overall"] == 70
    assert sys_["dimensions"]["clarity"]["findings"][0]["kind"] == "vague"
    assert sys_["versions_in_run"] == 1
    assert out["ask_first"][0]["action"] == "asked"
    assert _DashboardDB(POSTGRES_DSN).query_prompt_scores("not-a-uuid") == {"prompts": {}, "ask_first": []}


@requires_postgres
def test_query_ask_first_reads_back_event():
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.prompt_scoring.store import PromptStore

    store = PromptStore(PostgresSink(POSTGRES_DSN)._pool)
    span = str(uuid.uuid4())
    store.record_ask_first({"span_id": span, "conversation_id": "conv", "mode": "block", "action": "blocked",
                            "p_ambiguous": 0.9, "clarity": 25, "questions": ["q1", "q2"]})
    out = _DashboardDB(POSTGRES_DSN).query_ask_first(1)
    ev = next(e for e in out["events"] if e["span_id"] == span)
    assert ev["mode"] == "block" and ev["action"] == "blocked"
    assert ev["p_ambiguous"] == pytest.approx(0.9) and ev["clarity"] == 25
    assert ev["questions"] == ["q1", "q2"] and ev["run_llm_calls"] == 0 and ev["run_cost"] == 0.0
    assert out["counts"]["blocked"] >= 1


@requires_postgres
def test_run_prompt_fields_helper():
    import json
    from context_compiler._core import prompt_version
    from context_compiler.dashboard.server import _DashboardDB
    from context_compiler.metrics.postgres import PostgresSink
    from context_compiler.prompt_scoring.store import PromptStore

    store = PromptStore(PostgresSink(POSTGRES_DSN)._pool)
    span = str(uuid.uuid4())
    a = json.loads(prompt_version("system", "a " + uuid.uuid4().hex))
    b = json.loads(prompt_version("user", "b " + uuid.uuid4().hex))
    store.record_usage(span, "conv", "agent", {"system": a, "user": b})
    store.save_scores(a["hash"], [{"dimension": "clarity", "score": 90, "findings": []}], "m")
    store.save_scores(b["hash"], [{"dimension": "clarity", "score": 50, "findings": []},
                                  {"dimension": "x", "score": 70, "findings": []}], "m")
    store.record_ask_first({"span_id": span, "mode": "shadow", "action": "passed"})
    fields = _DashboardDB(POSTGRES_DSN).run_prompt_fields([span])
    assert fields[span] == {"prompt_min_score": 60, "ask_first_action": "passed", "readiness": None,
                            "prompt_scores": {"system": 90, "domain": None, "user": 60}}
