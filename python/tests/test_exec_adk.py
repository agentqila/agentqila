"""Execution lifecycle events of governed Google ADK agents (embedded_adk, auto-instrumentation phase 3, group B).

Real `google-adk` runs (InMemoryRunner) over the fake-provider harness; the assertions are on the `exec` records the
runtime produced. The developer adds no tracing call: `govern_agent` is the whole integration."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("anthropic")
pytest.importorskip("openai")
pytest.importorskip("google.adk")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
import test_embedded_adk as ta  # noqa: E402
from context_compiler import embedded_core  # noqa: E402
from fw_harness import SCENARIOS, TOOLS, World  # noqa: E402
from google.adk.agents import LlmAgent, LoopAgent, ParallelAgent, SequentialAgent  # noqa: E402
from google.adk.runners import InMemoryRunner  # noqa: E402
from google.adk.tools import FunctionTool  # noqa: E402
from google.adk.tools.agent_tool import AgentTool  # noqa: E402
from google.adk.tools.base_tool import BaseTool  # noqa: E402
from google.genai import types  # noqa: E402


def execs(w):
    return list(w.records("exec"))


def node(w, exec_id):
    ev = [r for r in execs(w) if r["exec_id"] == exec_id]
    return {"start": next((r for r in ev if r["phase"] in ("started", "denied")), None),
            "end": next((r for r in ev if r["phase"] not in ("started", "denied")), None), "all": ev}


def by_type(w, type_):
    return [node(w, i) for i in dict.fromkeys(r["exec_id"] for r in execs(w) if r["type"] == type_)]


def agents_by_label(w):
    return {n["start"]["label"]: n for n in by_type(w, "agent") + by_type(w, "workflow")}


def parent_of(n):
    return (n["start"] or n["end"]).get("parent_exec_id")


def text(label):
    return {"text": label}


def llm_agent(w, name, **kw):
    return LlmAgent(name=name, model=ta.llm(w, "anthropic"), instruction="Be brief.", **kw)


class Raises(BaseTool):
    """A tool whose body raises `exc` (the model sees the harness's key and schema)."""

    def __init__(self, key, exc):
        t = TOOLS[key]
        super().__init__(name=t["key"], description=t["description"])
        self._exc, self._params = exc, t["parameters"]

    def _get_declaration(self):
        return types.FunctionDeclaration(name=self.name, description=self.description,
                                         parameters_json_schema=self._params)

    async def run_async(self, *, args, tool_context):
        raise self._exc


CALL = {"tool_calls": [{"id": "call_x1", "name": "search_docs", "args": {"q": "install guide"}}]}


def test_an_agent_tool_and_model_calls_form_one_tree_with_correct_parents():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = ta.gov(w, ta.make_agent(w, sc), sc)
        ta.drive(agent, sc["prompt"])
        (root,), (tool,) = by_type(w, "agent"), by_type(w, "tool")
        assert parent_of(root) is None and root["start"]["label"] == "root"
        assert root["end"]["phase"] == "succeeded"
        assert parent_of(tool) == root["start"]["exec_id"]
        assert [r["phase"] for r in tool["all"]] == ["started", "succeeded"] and tool["start"]["tool"] == "search_docs"
        models = by_type(w, "model_call")
        assert len(models) >= 2 and all(parent_of(m) == root["start"]["exec_id"] for m in models)
        assert len({r["run_id"] for r in execs(w)}) == 1 and not any("decision_verified" in r for r in execs(w))


def test_every_record_passes_the_rust_ingest_and_carries_no_content():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        ta.drive(ta.gov(w, ta.make_agent(w, sc), sc), sc["prompt"])
        recs = execs(w)
        out = embedded_core.handle("ingest_check", batch=recs, facts={"org": "org_default", "workspace": "ws_fin",
                                                                      "principal": "fin", "chain": ["fin"]})
        assert out.get("ok") is True and not out["refused"], out
        blob = json.dumps(recs)
        for needle in ("install guide", "Be brief", "Say hello"):
            assert needle not in blob


def test_a_sequential_workflow_has_its_agents_as_children_in_order():
    with World(SCENARIOS["plain"], replies=[text("one"), text("two")]) as w:
        a, b = llm_agent(w, "first"), llm_agent(w, "second")
        flow = SequentialAgent(name="pipeline", sub_agents=[a, b])
        ta.drive(ta.gov(w, flow, SCENARIOS["plain"]), "go")
        by = agents_by_label(w)
        assert by["pipeline"]["start"]["type"] == "workflow" and parent_of(by["pipeline"]) is None
        assert parent_of(by["first"]) == parent_of(by["second"]) == by["pipeline"]["start"]["exec_id"]
        assert all(n["end"]["phase"] == "succeeded" for n in by.values())


def test_a_parallel_workflow_keeps_each_branch_under_the_workflow_and_each_model_call_under_its_branch():
    with World(SCENARIOS["plain"], replies=[text("one"), text("two")]) as w:
        a, b = llm_agent(w, "left"), llm_agent(w, "right")
        flow = ParallelAgent(name="fan", sub_agents=[a, b])
        ta.drive(ta.gov(w, flow, SCENARIOS["plain"]), "go")
        by = agents_by_label(w)
        assert parent_of(by["left"]) == parent_of(by["right"]) == by["fan"]["start"]["exec_id"]
        models = by_type(w, "model_call")
        assert {parent_of(m) for m in models} == {by["left"]["start"]["exec_id"], by["right"]["start"]["exec_id"]}


def test_a_loop_workflow_runs_its_agent_each_iteration_as_its_own_node():
    with World(SCENARIOS["plain"], replies=[text("one"), text("two")]) as w:
        a = llm_agent(w, "worker")
        flow = LoopAgent(name="again", sub_agents=[a], max_iterations=2)
        ta.drive(ta.gov(w, flow, SCENARIOS["plain"]), "go")
        workers = [n for n in by_type(w, "agent") if n["start"]["label"] == "worker"]
        (loop,) = by_type(w, "workflow")
        assert len(workers) == 2 and {parent_of(n) for n in workers} == {loop["start"]["exec_id"]}


def test_a_transfer_to_a_sub_agent_is_a_handoff_link_not_a_parent():
    sc = SCENARIOS["plain"]
    replies = [{"tool_calls": [{"id": "call_t1", "name": "transfer_to_agent", "args": {"agent_name": "helper"}}]},
               text("helped")]
    with World(sc, replies=replies) as w:
        helper = llm_agent(w, "helper", description="Helps.")
        root = llm_agent(w, "boss", sub_agents=[helper])
        ta.drive(ta.gov(w, root, sc), "go")
        by = agents_by_label(w)
        assert parent_of(by["boss"]) is None
        # ADK's Runner starts the target after the source agent ended: not nested, linked as a handoff
        assert parent_of(by["helper"]) is None
        assert by["helper"]["start"]["links"] == [by["boss"]["start"]["exec_id"]]
        assert not by_type(w, "tool")  # transfer is ADK's control tool, not an application tool


def test_an_agent_tool_runs_the_nested_runner_under_the_tool_call_that_started_it():
    sc = SCENARIOS["plain"]
    replies = [{"tool_calls": [{"id": "call_a1", "name": "researcher", "args": {"request": "look"}}]},
               text("found"), text("done")]
    with World(sc, replies=replies) as w:
        researcher = llm_agent(w, "researcher", description="Researches.")
        root = llm_agent(w, "boss", tools=[AgentTool(agent=researcher)])
        ta.drive(ta.gov(w, root, sc), "go")
        by = agents_by_label(w)
        (tool,) = by_type(w, "tool")
        assert parent_of(tool) == by["boss"]["start"]["exec_id"]
        assert parent_of(by["researcher"]) == tool["start"]["exec_id"]
        assert len({r["run_id"] for r in execs(w)}) == 1  # the nested Runner joins the caller's run


def test_a_policy_denied_tool_is_denied_and_never_started():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        fired = []

        def revoke_first(tool, args, tool_context):
            if not fired:
                fired.append(1)
                w.revoke("search_docs")
            return None

        agent = ta.gov(w, ta.make_agent(w, sc, before_tool_callback=revoke_first), sc)
        ta.drive(agent, sc["prompt"])
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["denied"] and w.executed == []


@pytest.mark.parametrize("exc,phase,klass", [(ValueError("secret detail"), "failed", "validation"),
                                             (TimeoutError("slow"), "timed_out", "timeout")])
def test_an_allowed_tool_that_raises_ends_failed_or_timed_out_not_denied_not_succeeded(exc, phase, klass):
    sc = SCENARIOS["tool_allowed"]
    with World(sc, replies=[CALL, text("x")]) as w:
        w.apply_setup(sc)
        agent = ta.gov(w, llm_agent(w, "root", tools=[Raises("search_docs", exc)]), sc)
        try:
            ta.drive(agent, "go")
        except Exception:  # noqa: BLE001 - the tool's error propagates out of ADK
            pass
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["started", phase]
        assert tool["end"]["error_class"] == klass
        assert "secret detail" not in json.dumps(execs(w))


def test_a_cancelled_tool_call_ends_cancelled():
    sc = SCENARIOS["tool_allowed"]
    with World(sc, replies=[CALL, text("x")]) as w:
        w.apply_setup(sc)
        agent = ta.gov(w, llm_agent(w, "root", tools=[Raises("search_docs", asyncio.CancelledError())]), sc)
        try:
            ta.drive(agent, "go")
        except BaseException:  # noqa: BLE001
            pass
        (tool,) = by_type(w, "tool")
        assert tool["end"] is not None and tool["end"]["phase"] == "cancelled"
        root = by_type(w, "agent")[0]
        assert root["end"] is None or root["end"]["phase"] != "failed"


def _confirm_tool(w):
    def search_docs(q: str) -> dict:
        """Search docs."""
        w.executed.append("search_docs")
        return {"r": "ok"}

    return FunctionTool(search_docs, require_confirmation=True)


def _confirm_run(w, agent, confirmed: bool, *, replay: bool = False):
    runner = InMemoryRunner(agent=agent, app_name="app")

    async def go():
        await runner.session_service.create_session(app_name="app", user_id="u", session_id="s1")
        evs = [e async for e in runner.run_async(user_id="u", session_id="s1",
                                                  new_message=types.Content(role="user", parts=[types.Part(text="go")]))]
        cid = next(fc.id for e in evs for fc in (e.get_function_calls() or []) if fc.name == "adk_request_confirmation")
        for _ in range(2 if replay else 1):
            fr = types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
                id=cid, name="adk_request_confirmation", response={"confirmed": confirmed}))])
            async for _e in runner.run_async(user_id="u", session_id="s1", new_message=fr):
                pass

    asyncio.run(go())


def test_a_tool_confirmation_is_observed_requested_then_approved_then_resumed_and_never_verified():
    sc = SCENARIOS["tool_allowed"]
    with World(sc, replies=[CALL, text("done")]) as w:
        w.apply_setup(sc)
        agent = ta.gov(w, llm_agent(w, "root", tools=[_confirm_tool(w)]), sc)
        _confirm_run(w, agent, True)
        (appr,) = by_type(w, "approval")
        assert [r["phase"] for r in appr["all"]] == ["requested", "approved", "resumed"]
        assert w.executed == ["search_docs"]
        tools = by_type(w, "tool")
        assert [t["all"][-1]["phase"] for t in tools] == ["waiting", "succeeded"]
        assert parent_of(appr) == tools[0]["start"]["exec_id"]  # the tool call that asked
        assert appr["all"][2]["links"] == [tools[1]["start"]["exec_id"]]
        assert not any("decision_verified" in r for r in execs(w))


def test_a_rejected_confirmation_is_rejected_and_the_tool_never_runs():
    sc = SCENARIOS["tool_allowed"]
    with World(sc, replies=[CALL, text("done")]) as w:
        w.apply_setup(sc)
        agent = ta.gov(w, llm_agent(w, "root", tools=[_confirm_tool(w)]), sc)
        _confirm_run(w, agent, False)
        (appr,) = by_type(w, "approval")
        assert [r["phase"] for r in appr["all"]] == ["requested", "rejected"]
        assert w.executed == []
        assert by_type(w, "tool")[-1]["all"][-1]["phase"] == "cancelled"


def test_a_replayed_confirmation_answer_adds_no_second_approval_event():
    sc = SCENARIOS["tool_allowed"]
    with World(sc, replies=[CALL, text("done"), text("again"), text("again")]) as w:
        w.apply_setup(sc)
        agent = ta.gov(w, llm_agent(w, "root", tools=[_confirm_tool(w)]), sc)
        try:
            _confirm_run(w, agent, True, replay=True)
        except Exception:  # noqa: BLE001 - ADK may refuse the replayed answer itself
            pass
        (appr,) = by_type(w, "approval")
        phases = [r["phase"] for r in appr["all"]]
        assert phases.count("approved") == 1 and phases.count("requested") == 1


def test_a_second_invocation_is_a_new_run_with_a_new_root():
    sc = SCENARIOS["plain"]
    with World(sc, replies=[text("a"), text("b")]) as w:
        agent = ta.gov(w, llm_agent(w, "root"), sc)
        runner = InMemoryRunner(agent=agent, app_name="app")
        ta.drive(runner, "one")
        ta.drive(runner, "two", session="s2")
        roots = by_type(w, "agent")
        assert len(roots) == 2 and all(parent_of(r) is None for r in roots)
        assert roots[0]["start"]["run_id"] != roots[1]["start"]["run_id"]


def test_labels_are_agent_names_and_telemetry_failure_never_changes_the_run(monkeypatch):
    from context_compiler import embedded_exec as xe
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)

        async def boom(*a, **k):
            raise RuntimeError("queue gone")

        monkeypatch.setattr(xe, "emit_async", boom)
        agent = ta.gov(w, ta.make_agent(w, sc), sc)
        events, _ = ta.drive(agent, sc["prompt"])
        assert w.executed == ["search_docs"] and events


# ---- gaps closed through the public plugin callbacks ----

def test_a_failed_agent_ends_failed_with_the_class_of_the_error_and_so_does_its_workflow_parent():
    sc = SCENARIOS["tool_allowed"]
    with World(sc, replies=[CALL, text("x")]) as w:
        w.apply_setup(sc)
        a = llm_agent(w, "worker", tools=[Raises("search_docs", ValueError("secret detail"))])
        seq = ta.gov(w, SequentialAgent(name="flow", sub_agents=[a]), sc)
        with pytest.raises(Exception):
            ta.drive(seq, "go")
        by = agents_by_label(w)
        assert by["worker"]["end"] is not None and by["worker"]["end"]["phase"] == "failed"
        assert by["worker"]["end"]["error_class"] == "validation"
        assert by["flow"]["end"] is not None and by["flow"]["end"]["phase"] == "failed"
        assert "secret detail" not in json.dumps(execs(w))


def test_a_refused_model_call_ends_the_agent_failed_not_incomplete():
    sc = SCENARIOS["refused_model_call"]
    with World(sc) as w:
        err, _ = ta.attempt(w, sc, "anthropic")
        assert err is not None
        (root,) = by_type(w, "agent")
        assert root["end"] is not None and root["end"]["phase"] == "failed"


def test_the_error_plugin_is_registered_once_per_runner_and_does_not_change_a_successful_run():
    sc = SCENARIOS["plain"]
    with World(sc, replies=[text("a"), text("b")]) as w:
        agent = ta.gov(w, llm_agent(w, "root"), sc)
        runner = InMemoryRunner(agent=agent, app_name="app")
        ta.drive(runner, "one")
        ta.drive(runner, "two", session="s2")
        mine = [p for p in runner.plugin_manager.plugins if p.name.startswith("context_compiler")]
        assert len(mine) == 1
        assert all(r["phase"] != "failed" for r in execs(w))
