"""Agent metrics in the runner (plan 2026-11-07, Task 11): tool-call correctness, trajectory match, step efficiency,
task completion, plan adherence. Offline."""
from __future__ import annotations

import json

import pytest

from context_compiler import eval_datasets as ed
from context_compiler import eval_judge as ej
from context_compiler import eval_runner as er


def run_one(item, reply, metrics, judge=None, **kw):
    ds = ed.from_items("g", [item])
    store = er.MemoryStore()
    cfg = er.EvalConfig(dataset=ds, target=er.CallableTarget(lambda x: reply), judge=judge, metrics=metrics, env={}, git_sha="", **kw)
    er.run(store, er.start_run(store, cfg), cfg)
    return {r["metric"]: r for r in store.list_scores(next(iter(store.runs)))}


ITEM = {"item_id": "a", "input": "weather in Oslo?", "expected_steps": 5,
        "expected_tools": [{"name": "get_weather", "args": {"city": "Oslo"}}, {"name": "reply"}]}


def calls(*specs):
    return [{"name": n, **({"args": a} if a is not None else {})} for n, a in specs]


def test_a_wrong_argument_is_a_failure_naming_the_argument_and_not_its_value():
    reply = {"output": "x", "tool_calls": calls(("get_weather", {"city": "Bergen"}), ("reply", None))}
    r = run_one(ITEM, reply, ["tool_call_correctness"])["tool_call_correctness"]
    assert r["pass"] is False and r["score"] == 0.5
    assert "get_weather.city" in r["reason"] and "Bergen" not in r["reason"] and "Oslo" not in r["reason"]
    assert (r["judge_model"], r["rubric_id"], r["cost_usd"]) == ("tool_match", "tool_call_correctness", 0)


def test_correct_calls_pass_and_an_extra_harmless_tool_passes_subset_only():
    reply = {"output": "x", "tool_calls": calls(("get_weather", {"city": "Oslo", "unit": "c"}), ("log", None), ("reply", None))}
    r = run_one(ITEM, reply, ["tool_call_correctness"])["tool_call_correctness"]
    assert r["score"] == 1.0 and r["pass"] is True
    r = run_one(ITEM, reply, ["tool_call_correctness"], tool_mode="exact")["tool_call_correctness"]
    assert r["pass"] is False and r["score"] == pytest.approx(2 / 3)


def test_an_order_swap_fails_ordered_mode():
    reply = {"output": "x", "tool_calls": calls(("reply", None), ("get_weather", {"city": "Oslo"}))}
    assert run_one(ITEM, reply, ["tool_call_correctness"], tool_mode="ordered")["tool_call_correctness"]["pass"] is False
    assert run_one(ITEM, reply, ["tool_call_correctness"])["tool_call_correctness"]["pass"] is True


def test_a_loop_reported_by_the_trace_is_carried_not_recomputed():
    reply = {"output": "x", "loop_detected": True, "tool_calls": calls(("get_weather", {"city": "Oslo"}), ("reply", None))}
    r = run_one(ITEM, reply, ["tool_call_correctness"])["tool_call_correctness"]
    assert "loop reported by the trace" in r["reason"] and r["score"] == 1.0


def test_trajectory_match_and_step_efficiency():
    reply = {"output": "x", "steps": 10, "tool_calls": calls(("reply", None), ("get_weather", {"city": "Oslo"}))}
    rows = run_one(ITEM, reply, ["trajectory_match", "step_efficiency"])
    assert rows["trajectory_match"]["score"] == 0.5 and rows["step_efficiency"]["score"] == 0.5
    assert rows["step_efficiency"]["judge_model"] == "tool_match"


def test_not_measurable_cells_are_unscored_with_codes_never_zero():
    rows = run_one({"item_id": "a", "input": "q"}, {"output": "x"},
                   ["tool_call_correctness", "trajectory_match", "step_efficiency"])
    assert {r["unscored_code"] for r in rows.values()} == {"not_measurable_no_expected_tools", "not_measurable_no_steps"}
    assert all(r["score"] is None for r in rows.values())
    rows = run_one(ITEM, {"output": "x"}, ["tool_call_correctness", "step_efficiency"])
    assert rows["tool_call_correctness"]["unscored_code"] == "not_measurable_no_tool_calls_recorded"
    assert rows["step_efficiency"]["unscored_code"] == "not_measurable_no_steps"


def test_task_completion_is_the_reference_check_when_the_item_has_one_else_the_rubric():
    item = {"item_id": "a", "input": "q", "check": {"type": "contains", "expected": "done"}}
    r = run_one(item, {"output": "all done"}, ["task_completion"])["task_completion"]
    assert r["score"] == 1.0 and r["judge_model"] == "reference_check"
    r = run_one(item, {"output": "nope"}, ["task_completion"])["task_completion"]
    assert r["score"] == 0.0
    plain = {"item_id": "b", "input": "q", "expected_output": "x"}
    r = run_one(plain, {"output": "something"}, ["task_completion"], judge=ej.StubRubricJudge())["task_completion"]
    assert r["rubric_id"] == "task_completion" and r["judge_model"] == "stub" and r["score"] is not None
    with pytest.raises(ValueError, match="needs a judge"):
        run_one(plain, {"output": "x"}, ["task_completion"])


def test_plan_adherence_judges_the_plan_against_the_steps_and_needs_a_plan():
    seen = {}

    class J(ej.StubRubricJudge):
        def score(self, rubric, *, input, output, expected="", context=()):
            seen.update(rubric=rubric.id, plan=input, steps=output)
            return ej.JudgeReply(json.dumps({"score": 4, "reason": "ok"}), rubric.id, rubric.version, cost_known=True)

    item = {"item_id": "a", "input": "q", "metadata": {"plan": "1. look up 2. reply"}}
    reply = {"output": "x", "tool_calls": calls(("lookup", {"k": 1}), ("reply", None))}
    r = run_one(item, reply, ["plan_adherence"], judge=J())["plan_adherence"]
    assert r["score"] == 0.75 and seen["rubric"] == "plan_adherence" and seen["plan"] == "1. look up 2. reply"
    assert "1. lookup" in seen["steps"] and "2. reply" in seen["steps"]
    r = run_one({"item_id": "a", "input": "q"}, reply, ["plan_adherence"], judge=J())["plan_adherence"]
    assert r["unscored_code"] == "not_measurable_no_plan"


def test_the_rubrics_mark_their_inputs_as_data():
    for rid in ("task_completion", "plan_adherence"):
        assert "DATA" in ej.load_rubric(rid).prompt


def test_exact_matches_are_paired_before_near_misses():
    item = {"item_id": "a", "input": "q", "expected_tools": [{"name": "t", "args": {"a": 1}}, {"name": "t", "args": {"a": 2}}]}
    reply = {"output": "x", "tool_calls": calls(("t", {"a": 2}), ("t", {"a": 3}))}
    r = run_one(item, reply, ["tool_call_correctness"])["tool_call_correctness"]
    assert r["score"] == 0.5 and r["pass"] is False and "t.a wrong or missing" in r["reason"]
