"""Microsoft Agent Framework on the embedded runtime: tool governance and exec lifecycle events from real agent and
workflow runs with a scripted chat client (embedded_msaf; Phase 3 group D; spec H1-H5, T1-T4, A1-A3). Content-free."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("agent_framework")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_framework import (Agent, BaseChatClient, ChatMiddlewareLayer, ChatResponse, Content,  # noqa: E402
                             FunctionInvocationLayer, Message, WorkflowBuilder, WorkflowContext, WorkflowEvent,
                             executor, tool)
from fake_control_plane import FakeControlPlane  # noqa: E402

from context_compiler import embedded_frameworks as fw  # noqa: E402
from context_compiler import embedded_msaf as ms  # noqa: E402
from context_compiler.embedded import Refused, Runtime  # noqa: E402
from test_embedded_runtime import Clock  # noqa: E402

SECRET = "sk-prompt-secret-123"


class Scripted(FunctionInvocationLayer, ChatMiddlewareLayer, BaseChatClient):
    """A chat client that answers from a script: each step is a list of contents (a function call, or text)."""

    def __init__(self, *steps, **kw):
        super().__init__(**kw)
        self.steps = list(steps)

    def _inner_get_response(self, *, messages, stream, options, **kwargs):
        step = self.steps.pop(0) if self.steps else ["done"]
        if stream:
            from agent_framework import ChatResponseUpdate

            from agent_framework import ResponseStream

            async def updates():
                yield ChatResponseUpdate(role="assistant", contents=[
                    Content.from_text(c) if isinstance(c, str) else c for c in step])
            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

        async def go():
            return ChatResponse(messages=[Message(role="assistant", contents=step)])
        return go()


def call(name, cid, args='{"x": 1}'):
    return [Content.from_function_call(call_id=cid, name=name, arguments=args)]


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


def run(rt, agent, text="go", **kw):
    return asyncio.run(ms.cc_runner.run(rt, agent, text, **kw))


@tool(approval_mode="never_require")
def search_docs(x: int) -> str:
    """Search."""
    return SECRET


@tool(approval_mode="never_require")
def delete_repo(x: int) -> str:
    """Delete."""
    raise AssertionError("must never run")


@tool(approval_mode="never_require")
def flaky(x: int) -> str:
    """Throws."""
    raise ConnectionError(f"db down {SECRET}")


def test_agent_and_allowed_tool_are_a_tree_and_succeed(rt):
    agent = Agent(client=Scripted(call("search_docs", "call_1"), ["done"]), name="planner", tools=[search_docs])
    assert run(rt, agent, SECRET).text == "done"
    (a,), (t,) = of(rt, "agent", "started"), of(rt, "tool", "started")
    assert a["label"] == "planner" and "parent_exec_id" not in a
    assert t["parent_exec_id"] == a["exec_id"] and t["tool"] == "search_docs" and t["op_id"] == "call_1"
    assert t["attempt"] == 1 and t["policy_request_id"]
    assert [e["phase"] for e in of(rt, "tool")] == ["started", "succeeded"]
    assert [e["phase"] for e in of(rt, "agent")] == ["started", "succeeded"]
    assert SECRET not in json.dumps(execs(rt))


def test_denied_tool_never_starts_and_the_model_gets_the_refusal_text(rt):
    agent = Agent(client=Scripted(call("delete_repo", "call_9"), ["done"]), name="planner", tools=[delete_repo])
    res = run(rt, agent)
    assert res.text == "done"  # delete_repo would have raised AssertionError
    results = [c.result for m in res.messages for c in m.contents if c.type == "function_result"]
    assert len(results) == 1 and results[0].startswith("AgentQila refused this tool call (")
    assert results[0] == fw.REFUSAL_TEXT.format(code=results[0].split("(")[1].rstrip(")."))
    assert [e["phase"] for e in of(rt, "tool")] == ["denied"] and of(rt, "tool", "denied")[0]["tool"] == "delete_repo"


def test_allowed_tool_that_throws_is_failed_with_a_class_not_denied(rt):
    flaky_ok = tool(name="search_docs", approval_mode="never_require")(flaky.func)
    agent = Agent(client=Scripted(call("search_docs", "call_2"), ["done"]), name="planner", tools=[flaky_ok])
    run(rt, agent)  # the framework turns a tool error into a tool result and the run continues
    assert [e["phase"] for e in of(rt, "tool")] == ["started", "failed"]
    assert of(rt, "tool", "failed")[0]["error_class"] == "connection"
    assert [e["phase"] for e in of(rt, "agent")] == ["started", "succeeded"]
    assert not of(rt, "tool", "denied") and SECRET not in json.dumps(execs(rt))


def test_agent_as_tool_parents_the_inner_agent_to_the_tool_attempt(rt):
    inner = Agent(client=Scripted(call("search_docs", "in_1"), ["inner done"]), name="researcher", tools=[search_docs])
    inner_tool = inner.as_tool(name="search_docs", description="ask the researcher")
    outer = Agent(client=Scripted(call("search_docs", "out_1", '{"task": "q"}'), ["done"]), name="lead", tools=[inner_tool])
    govern = ms.govern_agent
    govern(rt, inner)
    assert run(rt, outer).text == "done"
    by = {e["exec_id"]: e for e in of(rt, None, "started")}
    lead = next(e for e in by.values() if e["type"] == "agent" and e["label"] == "lead")
    ask = next(e for e in by.values() if e.get("op_id") == "out_1")
    res = next(e for e in by.values() if e["type"] == "agent" and e["label"] == "researcher")
    leaf = next(e for e in by.values() if e.get("op_id") == "in_1")
    assert ask["parent_exec_id"] == lead["exec_id"] and res["parent_exec_id"] == ask["exec_id"]
    assert leaf["parent_exec_id"] == res["exec_id"] and len({e["run_id"] for e in execs(rt)}) == 1


@tool(approval_mode="always_require")
def search_docs_approved(x: int) -> str:
    """Needs approval."""
    return "ok"


def _approval_agent():
    return Agent(client=Scripted(call("search_docs", "call_ap"), ["done"]), name="ops",
                 tools=[tool(name="search_docs", approval_mode="always_require")(search_docs_approved.func)])


@pytest.mark.parametrize("approve", [True, False])
def test_approval_requested_then_decided_observe_only(rt, approve):
    agent = _approval_agent()
    session = agent.create_session()
    first = run(rt, agent, session=session)
    (req,) = of(rt, "approval", "requested")
    assert not of(rt, "tool")  # nothing started before a decision
    resp = first.user_input_requests[0].to_function_approval_response(approve)
    asyncio.run(ms.cc_runner.run(rt, agent, [Message(role="user", contents=[resp])], session=session))
    phases = [e["phase"] for e in of(rt, "approval")]
    assert phases == (["requested", "approved", "resumed"] if approve else ["requested", "rejected"])
    assert {e["exec_id"] for e in of(rt, "approval")} == {req["exec_id"]}
    assert all("decision_verified" not in e for e in execs(rt))
    assert [e["phase"] for e in of(rt, "tool")] == (["started", "succeeded"] if approve else [])


def test_an_ignored_approval_response_is_not_reported(rt):
    agent = _approval_agent()
    first = run(rt, agent, session=agent.create_session())
    resp = first.user_input_requests[0].to_function_approval_response(True)
    # a different (empty) session: the framework ignores the unbound response, so nothing is approved or resumed
    asyncio.run(ms.cc_runner.run(rt, agent, [Message(role="user", contents=[resp])], session=agent.create_session()))
    assert [e["phase"] for e in of(rt, "approval")] == ["requested"]


def test_streaming_run_is_an_agent_execution_ended_by_its_result(rt):
    agent = Agent(client=Scripted(call("delete_repo", "call_s"), ["done"]), name="planner", tools=[delete_repo])
    ms.govern_agent(rt, agent)

    async def main():
        with rt.acting_as(run="r_stream"):
            async for _ in agent.run("go", stream=True):
                pass
    asyncio.run(main())
    assert [e["phase"] for e in of(rt, "tool")] == ["denied"]
    assert [e["phase"] for e in of(rt, "agent")] == ["started", "succeeded"]
    assert of(rt, "tool", "denied")[0]["parent_exec_id"] == of(rt, "agent", "started")[0]["exec_id"]


def test_an_abandoned_stream_is_never_reported_as_success(rt):
    agent = Agent(client=Scripted(["a", "b"]), name="planner")
    ms.govern_agent(rt, agent)

    async def main():
        with rt.acting_as(run="r_abandon"):
            s = agent.run("go", stream=True)
            async for _ in s:
                break
            await s.aclose() if hasattr(s, "aclose") else None
    asyncio.run(main())
    assert not of(rt, "agent", "succeeded")


# ---- workflows ----

def _chain():
    @executor(id="a", input=str, output=str)
    async def a(m, ctx: WorkflowContext[str]):
        await ctx.send_message("x")

    @executor(id="b", input=str, output=str, workflow_output=str)
    async def b(m, ctx: WorkflowContext[str, str]):
        await ctx.yield_output("y")
    return a, b, WorkflowBuilder(start_executor=a, output_from=[b]).add_edge(a, b).build()


def test_workflow_executors_are_children_with_edge_links(rt):
    _, _, wf = _chain()
    res = asyncio.run(ms.cc_runner.run_workflow(rt, wf, "hi"))
    assert res.get_outputs() == ["y"]
    (w,) = of(rt, "workflow", "started")
    a, b = [next(e for e in of(rt, "custom", "started") if e["label"] == n) for n in "ab"]
    assert a["parent_exec_id"] == w["exec_id"] and b["parent_exec_id"] == w["exec_id"]
    assert b["links"] == [a["exec_id"]] and "links" not in a
    assert [e["phase"] for e in of(rt, "custom") if e["label"] == "b"] == ["started", "succeeded"]
    assert [e["phase"] for e in of(rt, "workflow")] == ["started", "succeeded"]
    assert len({e["run_id"] for e in execs(rt)}) == 1


def test_a_failing_executor_is_failed_and_the_workflow_fails(rt):
    @executor(id="boom", input=str, output=str, workflow_output=str)
    async def boom(m, ctx: WorkflowContext[str, str]):
        raise ConnectionError(f"down {SECRET}")
    wf = WorkflowBuilder(start_executor=boom, output_from=[boom]).build()
    with pytest.raises(Exception):  # noqa: B017 - whatever the SDK raises for a failed run
        asyncio.run(ms.cc_runner.run_workflow(rt, wf, "hi"))
    assert [e["phase"] for e in of(rt, "custom")] == ["started", "failed"]
    assert of(rt, "custom", "failed")[0]["error_class"] == "connection"
    assert of(rt, "workflow", "failed") and SECRET not in json.dumps(execs(rt))


def test_agent_in_a_workflow_executor_is_governed_and_a_child_of_the_workflow(rt):
    from agent_framework import AgentExecutor
    agent = Agent(client=Scripted(call("delete_repo", "wf_1"), ["done"]), name="worker", tools=[delete_repo])
    ex = AgentExecutor(agent, id="worker")
    wf = WorkflowBuilder(start_executor=ex, output_from=[ex]).build()
    asyncio.run(ms.cc_runner.run_workflow(rt, wf, "go"))
    (w,) = of(rt, "workflow", "started")
    (a,) = of(rt, "agent", "started")
    assert a["parent_exec_id"] == w["exec_id"]  # documented gap: not the executor
    assert [e["phase"] for e in of(rt, "tool")] == ["denied"]


def test_request_info_is_waiting_and_the_reply_is_resumed_once(rt):
    from agent_framework import Executor, handler, response_handler

    class Ask(Executor):
        @handler
        async def h(self, m: str, ctx: WorkflowContext[str, str]):
            await ctx.request_info("question", str)

        @response_handler
        async def r(self, original: str, resp: str, ctx: WorkflowContext[str, str]):
            await ctx.yield_output("got")

    ask = Ask(id="ask")
    wf = WorkflowBuilder(start_executor=ask, output_from=[ask]).build()
    first = asyncio.run(ms.cc_runner.run_workflow(rt, wf, "hi"))
    (waiting,) = of(rt, "custom", "waiting")
    rid = first.get_request_info_events()[0].request_id
    asyncio.run(ms.cc_runner.run_workflow(rt, wf, responses={rid: "yes"}))
    assert len(of(rt, "custom", "waiting")) == 1
    assert [e["phase"] for e in of(rt, "custom") if e["exec_id"] == waiting["exec_id"]] == ["waiting", "resumed"]
    assert not of(rt, "approval")  # a plain request_info is not an approval


def test_handoff_sent_is_a_link_on_the_target_never_a_parent(rt):
    @executor(id="triage", input=str, output=str)
    async def triage(m, ctx: WorkflowContext[str]):
        await ctx.add_event(WorkflowEvent("handoff_sent", data=type("HandoffSentEvent", (), {
            "source": "triage", "target": "billing"})()))
        await ctx.send_message("x")

    @executor(id="billing", input=str, output=str, workflow_output=str)
    async def billing(m, ctx: WorkflowContext[str, str]):
        await ctx.yield_output("ok")
    wf = WorkflowBuilder(start_executor=triage, output_from=[billing]).add_edge(triage, billing).build()
    asyncio.run(ms.cc_runner.run_workflow(rt, wf, "hi"))
    (w,) = of(rt, "workflow", "started")
    t, b = [next(e for e in of(rt, "custom", "started") if e["label"] == n) for n in ("triage", "billing")]
    assert b["parent_exec_id"] == w["exec_id"] and b["links"] == [t["exec_id"]]  # one link, not duplicated


def test_ambiguous_dependencies_add_no_link(rt):
    @executor(id="s1", input=str, output=str)
    async def s1(m, ctx: WorkflowContext[str]):
        await ctx.send_message("x")

    @executor(id="s2", input=str, output=str)
    async def s2(m, ctx: WorkflowContext[str]):
        await ctx.send_message("x")

    @executor(id="t", input=str, output=str, workflow_output=str)
    async def t(m, ctx: WorkflowContext[str, str]):
        await ctx.yield_output("ok")
    wf = (WorkflowBuilder(start_executor=s1, output_from=[t]).add_edge(s1, t).add_edge(s2, t)
          .add_edge(s1, s2).build())
    asyncio.run(ms.cc_runner.run_workflow(rt, wf, "hi"))
    assert all("links" not in e for e in of(rt, "custom", "started") if e["label"] == "t")  # two incoming groups


def test_local_mode_returns_the_objects_unchanged():
    agent = object()
    assert ms.govern_agent(None, agent) is agent and ms.middleware(None) == []
    assert ms.govern_workflow(None, agent) is agent


def test_govern_agent_is_idempotent_and_refuses_another_runtime(rt):
    agent = Agent(client=Scripted(), name="a")
    ms.govern_agent(rt, agent)
    n = len(agent.middleware)
    ms.govern_agent(rt, agent)
    assert len(agent.middleware) == n == 2
    cp2 = FakeControlPlane()
    other = Runtime(cp2.url, cp2.token(), "ws_other", transport=cp2, background=False)
    with pytest.raises(Refused):
        ms.govern_agent(other, agent)


def test_structure_check_names_what_is_missing(monkeypatch):
    monkeypatch.setattr(ms, "REQUIRES", ["agent_framework:Nope"])
    monkeypatch.setitem(ms._CLASSES, "mw", None)
    with pytest.raises(Refused) as ei:
        ms.middleware(object.__new__(Runtime))
    assert ei.value.code == "unsupported_framework_version"


# ---- orchestration builders (agent-framework-orchestrations 1.4.2 with core 1.26.0): real runs, scripted clients ----

orch = pytest.importorskip("agent_framework_orchestrations", reason="agent-framework-orchestrations not installed")


def _team_agent(name, *steps, tools=None):
    return Agent(client=Scripted(*steps), name=name, description=name, tools=tools or [],
                 require_per_service_call_history_persistence=True)  # HandoffBuilder demands the flag


def _run_team(rt, wf):
    asyncio.run(ms.cc_runner.run_workflow(rt, wf, "hi"))
    return {e["exec_id"]: e for e in of(rt, None, "started")}


def _spoke(conv, who):
    return any(getattr(m, "author_name", None) == who for m in conv)


def test_handoff_builder_is_a_team_with_handoff_links_on_the_responding_invocation_never_a_parent(rt):
    triage = _team_agent("triage", call("handoff_to_billing", "h1", "{}"), ["passing on"])
    billing = _team_agent("billing", call("handoff_to_support", "h2", "{}"), ["passing on"])
    support = _team_agent("support", ["support here"])
    wf = (orch.HandoffBuilder(participants=[triage, billing, support]).with_start_agent(triage)
          .with_termination_condition(lambda conv: _spoke(conv, "support")).build())
    by = _run_team(rt, wf)
    (team,) = of(rt, "team", "started")
    assert not of(rt, "workflow") and team["label"] == "Handoff" and "parent_exec_id" not in team
    assert [e["phase"] for e in of(rt, "team")] == ["started", "succeeded"]
    # every agent run and every executor invocation is a child of the team: a handoff is never a parent
    assert all(e["parent_exec_id"] == team["exec_id"] for e in by.values() if e["type"] in ("agent", "custom"))
    assert sorted(e["label"] for e in by.values() if e["type"] == "agent") == ["billing", "support", "triage"]
    # the responding invocation of the target carries the link to the invocation that handed off
    inv = lambda name: [e for e in by.values() if e["type"] == "custom" and e["label"] == name]  # noqa: E731
    triage_first = inv("triage")[0]
    billing_links = [e for e in inv("billing") if triage_first["exec_id"] in (e.get("links") or ())]
    assert billing_links, "billing's invocation after triage's handoff_sent has no link to triage"
    support_links = [e for e in inv("support") if any(by[l]["label"] == "billing" for l in (e.get("links") or ()))]
    assert support_links
    # the handoff tools are intercepted by the framework: they are not tool executions, nothing is invented
    assert not of(rt, "tool") and len({e["run_id"] for e in execs(rt)}) == 1


def test_handoff_builder_governs_the_cloned_agents_tools(rt):
    triage = _team_agent("triage", call("delete_repo", "d1"), ["done"], tools=[delete_repo])
    peer = _team_agent("peer", ["unused"])
    wf = (orch.HandoffBuilder(participants=[triage, peer]).with_start_agent(triage)
          .with_termination_condition(lambda conv: _spoke(conv, "triage")).build())
    _run_team(rt, wf)
    assert [e["phase"] for e in of(rt, "tool")] == ["denied"]  # the clone the builder made is the governed one
    assert of(rt, "tool", "denied")[0]["tool"] == "delete_repo"


def test_group_chat_builder_is_a_team_with_request_links_from_the_orchestrator(rt):
    alice = Agent(client=Scripted(call("search_docs", "c1"), ["alice says"]), name="alice", description="a",
                  tools=[search_docs])
    bob = Agent(client=Scripted(["bob says"]), name="bob", description="b")
    wf = orch.GroupChatBuilder(participants=[alice, bob], selection_func=lambda s: "alice" if s.current_round == 0
                               else "bob", max_rounds=2).build()
    by = _run_team(rt, wf)
    (team,) = of(rt, "team", "started")
    assert team["label"] == "GroupChat" and not of(rt, "workflow")
    orchs = [e for e in by.values() if e["type"] == "custom" and e["label"] == "group_chat_orchestrator"]
    assert len(orchs) == 3
    bob_inv = [e for e in by.values() if e["type"] == "custom" and e["label"] == "bob" and e.get("links")]
    # bob was asked by the SECOND orchestrator invocation (group_chat request event) and a link says exactly that; no link
    # points at the third (a later one) or at anything that is not an orchestrator invocation
    linked = {l for e in bob_inv for l in e["links"]}
    assert orchs[1]["exec_id"] in linked and linked <= {o["exec_id"] for o in orchs[:2]}
    a = next(e for e in by.values() if e["type"] == "agent" and e["label"] == "alice")
    t = next(e for e in by.values() if e["type"] == "tool")
    assert t["parent_exec_id"] == a["exec_id"] and a["parent_exec_id"] == team["exec_id"]


def test_magentic_builder_is_a_team_and_a_participant_tool_is_a_child_of_its_agent(rt):
    from agent_framework_orchestrations import MagenticManagerBase, MagenticProgressLedger, MagenticProgressLedgerItem

    class Mgr(MagenticManagerBase):
        def __init__(self):
            super().__init__(max_round_count=5)
            self.n = 0

        async def plan(self, c):
            return Message(role="assistant", contents=["plan"])

        async def replan(self, c):
            return Message(role="assistant", contents=["replan"])

        async def create_progress_ledger(self, c):
            self.n += 1
            it = lambda a: MagenticProgressLedgerItem(reason="r", answer=a)  # noqa: E731
            return MagenticProgressLedger(
                is_request_satisfied=it(self.n > 2), is_in_loop=it(False), is_progress_being_made=it(True),
                next_speaker=it("alice" if self.n == 1 else "bob"), instruction_or_question=it("do it"))

        async def prepare_final_answer(self, c):
            return Message(role="assistant", contents=["final"])
    alice = Agent(client=Scripted(call("search_docs", "m1"), ["a"]), name="alice", description="a", tools=[search_docs])
    bob = Agent(client=Scripted(["b"]), name="bob", description="b")
    by = _run_team(rt, orch.MagenticBuilder(participants=[alice, bob], manager=Mgr()).build())
    (team,) = of(rt, "team", "started")
    assert team["label"] == "Magentic" and not of(rt, "workflow")
    a = next(e for e in by.values() if e["type"] == "agent" and e["label"] == "alice")
    assert next(e for e in by.values() if e["type"] == "tool")["parent_exec_id"] == a["exec_id"]
    orchs = [e["exec_id"] for e in by.values() if e["type"] == "custom" and e["label"] == "magentic_orchestrator"]
    bob_links = [l for e in by.values() if e["type"] == "custom" and e["label"] == "bob" for l in (e.get("links") or ())]
    assert bob_links and set(bob_links) <= set(orchs)
    assert [e["phase"] for e in of(rt, "team")] == ["started", "succeeded"]


def test_a_plain_workflow_with_orchestrator_like_names_stays_a_workflow(rt):
    @executor(id="group_chat_orchestrator", input=str, output=str, workflow_output=str)
    async def x(m, ctx: WorkflowContext[str, str]):
        await ctx.yield_output("y")
    wf = WorkflowBuilder(start_executor=x, output_from=[x], name="GroupChat").build()
    asyncio.run(ms.cc_runner.run_workflow(rt, wf, "hi"))
    assert of(rt, "workflow", "started") and not of(rt, "team")
