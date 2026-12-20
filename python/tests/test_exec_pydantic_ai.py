"""Pydantic AI on the embedded runtime: tool governance and exec lifecycle events from real agent runs with scripted
FunctionModels (embedded_pydantic_ai; Phase 3 group D; spec H1-H5, T1-T4, A1-A3). Content-free assertions throughout."""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip("pydantic_ai")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_control_plane import FakeControlPlane  # noqa: E402
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults, ModelRetry, ToolDenied  # noqa: E402
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart  # noqa: E402
from pydantic_ai.models.function import AgentInfo, FunctionModel  # noqa: E402

from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler import embedded_pydantic_ai as pai  # noqa: E402
from context_compiler.embedded import Refused, Runtime  # noqa: E402
from test_embedded_runtime import Clock  # noqa: E402

SECRET = "sk-prompt-secret-123"


@pytest.fixture
def rt():
    cp, clock = FakeControlPlane(), Clock()
    r = Runtime(cp.url, cp.token(), "ws_fin", transport=cp, clock=clock.m, wall=clock.w, background=False)
    yield r
    r.close()


def execs(rt):
    return [r for _, r in list(rt._usage) + list(rt._telemetry) if r.get("kind") == "exec"]


def of(rt, type=None, phase=None):
    return [e for e in execs(rt) if (type is None or e["type"] == type) and (phase is None or e["phase"] == phase)]


def scripted(*calls):
    """A model that makes each (tool, call_id) in turn, then answers `done`."""
    todo = list(calls)

    def model(msgs, info: AgentInfo):
        if not todo:
            return ModelResponse(parts=[TextPart("done")])
        name, cid = todo.pop(0)
        return ModelResponse(parts=[ToolCallPart(name, {"x": 1}, tool_call_id=cid)])
    return FunctionModel(model)


def run(rt, agent, prompt="go", **kw):
    return asyncio.run(pai.cc_runner.run(rt, agent, prompt, **kw))


def test_agent_and_allowed_tool_are_a_tree_and_succeed(rt):
    agent = Agent(scripted(("search_docs", "call_1")), name="planner")

    @agent.tool_plain
    def search_docs(x: int) -> str:
        return SECRET

    assert run(rt, agent, SECRET).output == "done"
    (a,) = of(rt, "agent", "started")
    (t,) = of(rt, "tool", "started")
    assert a["label"] == "planner" and "parent_exec_id" not in a
    assert t["parent_exec_id"] == a["exec_id"] and t["tool"] == "search_docs" and t["op_id"] == "call_1"
    assert t["attempt"] == 1 and "retry_layer" not in t and t["policy_request_id"]
    assert [e["phase"] for e in of(rt, "tool")] == ["started", "succeeded"]
    assert [e["phase"] for e in of(rt, "agent")] == ["started", "succeeded"]
    assert SECRET not in json.dumps(execs(rt))


def test_denied_tool_never_starts_and_the_model_gets_the_refusal_text(rt):
    ran = []
    agent = Agent(scripted(("delete_repo", "call_9")), name="planner")

    @agent.tool_plain
    def delete_repo(x: int) -> str:
        ran.append(1)
        return "deleted"

    res = run(rt, agent)
    assert res.output == "done" and not ran
    returned = [p.content for m in res.all_messages() for p in getattr(m, "parts", ()) if isinstance(p, ToolReturnPart)]
    (denied,) = of(rt, "tool", "denied")
    assert len(returned) == 1 and returned[0].startswith("AgentQila refused this tool call (")
    assert returned[0] == fw.REFUSAL_TEXT.format(code=returned[0].split("(")[1].rstrip(")."))
    assert denied["tool"] == "delete_repo"
    assert [e["phase"] for e in of(rt, "tool")] == ["denied"]


def test_allowed_tool_that_throws_is_failed_with_a_class_not_denied(rt):
    agent = Agent(scripted(("search_docs", "call_2")), name="planner")

    @agent.tool_plain
    def search_docs(x: int) -> str:
        raise ConnectionError(f"db down {SECRET}")

    with pytest.raises(ConnectionError):
        run(rt, agent)
    assert [e["phase"] for e in of(rt, "tool")] == ["started", "failed"]
    assert of(rt, "tool", "failed")[0]["error_class"] == "connection"
    assert [e["phase"] for e in of(rt, "agent")] == ["started", "failed"]
    assert not of(rt, "tool", "denied") and SECRET not in json.dumps(execs(rt))


def test_model_retry_is_a_second_attempt_on_the_tool_layer(rt):
    n = []
    agent = Agent(scripted(("search_docs", "call_a"), ("search_docs", "call_b")), name="planner")

    @agent.tool_plain
    def search_docs(x: int) -> str:
        n.append(1)
        if len(n) == 1:
            raise ModelRetry("try again")
        return "ok"

    run(rt, agent)
    started = of(rt, "tool", "started")
    assert [(e["op_id"], e["attempt"]) for e in started] == [("call_a", 1), ("call_b", 2)]
    assert started[1]["retry_layer"] == "tool" and "retry_layer" not in started[0]
    phases = [e["phase"] for e in of(rt, "tool")]
    assert phases.count("failed") == 1 and phases.count("succeeded") == 1


def test_sync_tool_in_a_worker_thread_keeps_its_parent(rt):
    agent = Agent(scripted(("search_docs", "call_t")), name="planner")
    seen = {}

    @agent.tool_plain
    def search_docs(x: int) -> str:
        seen["worker"] = threading.current_thread() is not threading.main_thread()
        return "ok"

    run(rt, agent)
    (a,), (t,) = of(rt, "agent", "started"), of(rt, "tool", "started")
    assert t["parent_exec_id"] == a["exec_id"]


def test_agent_delegation_parents_the_inner_agent_to_the_tool_attempt(rt):
    inner = Agent(scripted(("search_docs", "in_2")), name="researcher", capabilities=[pai.capability(rt)])

    @inner.tool_plain
    def search_docs(x: int) -> str:
        return "ok"

    outer = Agent(scripted(("search_docs", "out_2")), name="lead")

    @outer.tool_plain
    async def search_docs(x: int) -> str:  # noqa: F811 - the outer tool is the delegation point
        return (await inner.run("q")).output

    run(rt, outer)
    by = {e["exec_id"]: e for e in of(rt, None, "started")}
    lead = next(e for e in by.values() if e["type"] == "agent" and e["label"] == "lead")
    ask = next(e for e in by.values() if e.get("op_id") == "out_2")
    res = next(e for e in by.values() if e["type"] == "agent" and e["label"] == "researcher")
    leaf = next(e for e in by.values() if e.get("op_id") == "in_2")
    assert ask["parent_exec_id"] == lead["exec_id"] and res["parent_exec_id"] == ask["exec_id"]
    assert leaf["parent_exec_id"] == res["exec_id"]
    assert len({e["run_id"] for e in execs(rt)}) == 1


def test_approval_requested_then_approved_and_resumed_observe_only(rt):
    ran = []
    agent = Agent(scripted(("search_docs", "call_ap")), name="ops", output_type=[str, DeferredToolRequests])

    @agent.tool_plain(requires_approval=True)
    def search_docs(x: int) -> str:
        ran.append(1)
        return "ok"

    first = run(rt, agent)
    assert isinstance(first.output, DeferredToolRequests) and not ran
    (req,) = of(rt, "approval", "requested")
    assert not of(rt, "tool")  # nothing started before the approval is decided
    second = run(rt, agent, message_history=first.all_messages(),
                 deferred_tool_results=DeferredToolResults(approvals={"call_ap": True}))
    assert second.output == "done" and ran
    assert [e["phase"] for e in of(rt, "approval")] == ["requested", "approved", "resumed"]
    assert {e["exec_id"] for e in of(rt, "approval")} == {req["exec_id"]}
    assert all("decision_verified" not in e for e in execs(rt))
    assert [e["phase"] for e in of(rt, "tool")] == ["started", "succeeded"]


def test_approval_rejected_is_observed_and_the_tool_never_runs(rt):
    ran = []
    agent = Agent(scripted(("search_docs", "call_rj")), name="ops", output_type=[str, DeferredToolRequests])

    @agent.tool_plain(requires_approval=True)
    def search_docs(x: int) -> str:
        ran.append(1)
        return "ok"

    first = run(rt, agent)
    run(rt, agent, message_history=first.all_messages(),
        deferred_tool_results=DeferredToolResults(approvals={"call_rj": ToolDenied("no")}))
    assert not ran
    assert [e["phase"] for e in of(rt, "approval")] == ["requested", "rejected"]
    assert not of(rt, "tool") and not of(rt, "approval", "approved")


def test_requested_is_not_double_counted_when_the_hook_replays(rt):
    cap = pai.capability(rt)
    reqs = DeferredToolRequests(approvals=[ToolCallPart("search_docs", {"x": 1}, tool_call_id="call_r")])

    async def main():
        with rt.acting_as(run="r_replay"):
            await cap.handle_deferred_tool_calls(None, requests=reqs)
            await cap.handle_deferred_tool_calls(None, requests=reqs)
    asyncio.run(main())
    assert len(of(rt, "approval", "requested")) == 1


def test_iter_run_is_one_agent_execution_with_the_tool_under_it(rt):
    agent = Agent(scripted(("search_docs", "call_i")), name="planner")

    @agent.tool_plain
    def search_docs(x: int) -> str:
        return "ok"

    async def main():
        nodes = []
        async with pai.cc_runner.iter(rt, agent, "go") as r:
            async for node in r:
                nodes.append(type(node).__name__)
        return nodes
    assert len(asyncio.run(main())) >= 3
    assert [e["phase"] for e in of(rt, "agent")] == ["started", "succeeded"]  # nodes are not executions
    assert of(rt, "tool", "started")[0]["parent_exec_id"] == of(rt, "agent", "started")[0]["exec_id"]


def test_capability_given_to_the_agent_directly_works_without_the_runner(rt):
    agent = Agent(scripted(("search_docs", "call_d")), name="planner", capabilities=[pai.capability(rt)])

    @agent.tool_plain
    def search_docs(x: int) -> str:
        return "ok"

    asyncio.run(agent.run("go"))  # no binding scope: the agent scope mints the run for everything inside
    assert [e["phase"] for e in of(rt, "tool")] == ["started", "succeeded"]
    assert len({e["run_id"] for e in execs(rt)}) == 1


def test_local_mode_returns_the_objects_unchanged():
    agent = object()
    assert pai.govern_agent(None, agent) is agent and pai.capability(None) is None


def test_structure_check_names_what_is_missing(monkeypatch):
    monkeypatch.setattr(pai, "REQUIRES", ["pydantic_ai.capabilities:AbstractCapability.nope"])
    with pytest.raises(Refused) as ei:
        pai.govern_agent(object.__new__(Runtime), object())
    assert ei.value.code == "unsupported_framework_version"
