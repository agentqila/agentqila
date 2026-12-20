"""Execution lifecycle events of governed Strands agents, graphs and swarms (embedded_strands, auto-instrumentation phase 3,
group B).

Real `strands-agents` runs over the fake-provider harness (skipped when the package is not installed); the assertions are
on the `exec` records the runtime produced. The developer adds no tracing call: `govern_agent` / `govern_multi_agent` is
the whole integration."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("anthropic")
pytest.importorskip("openai")
pytest.importorskip("strands")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import fw_harness as h  # noqa: E402
import test_fw_strands as ts  # noqa: E402
from context_compiler import embedded_core  # noqa: E402
from context_compiler.embedded_strands import govern_agent, govern_multi_agent  # noqa: E402
from fw_harness import SCENARIOS, World  # noqa: E402
from strands import Agent  # noqa: E402
from strands.hooks import AfterToolCallEvent, BeforeToolCallEvent  # noqa: E402


def execs(w):
    return list(w.records("exec"))


def node(w, exec_id):
    ev = [r for r in execs(w) if r["exec_id"] == exec_id]
    return {"start": next((r for r in ev if r["phase"] in ("started", "denied")), None),
            "end": next((r for r in ev if r["phase"] not in ("started", "denied")), None), "all": ev}


def by_type(w, type_):
    return [node(w, i) for i in dict.fromkeys(r["exec_id"] for r in execs(w) if r["type"] == type_)]


def by_label(w, type_):
    return {n["start"]["label"]: n for n in by_type(w, type_)}


def parent_of(n):
    return (n["start"] or n["end"]).get("parent_exec_id")


def text(t):
    return {"text": t}


def call(i, name="search_docs", **args):
    return {"tool_calls": [{"id": i, "name": name, "args": args or {"q": "install guide"}}]}


@pytest.mark.parametrize("mode", ts.MODES)
def test_an_agent_its_tool_and_model_calls_form_one_tree(mode):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        ts.drive(ts.gov(w, ts.make_agent(w, sc), sc), sc["prompt"], mode)
        (agent,), (tool,) = by_type(w, "agent"), by_type(w, "tool")
        assert parent_of(agent) is None and agent["end"]["phase"] == "succeeded"
        assert parent_of(tool) == agent["start"]["exec_id"]
        assert [r["phase"] for r in tool["all"]] == ["started", "succeeded"] and tool["start"]["tool"] == "search_docs"
        models = by_type(w, "model_call")
        assert len(models) >= 2 and all(parent_of(m) == agent["start"]["exec_id"] for m in models)
        assert len({r["run_id"] for r in execs(w)}) == 1 and not any("decision_verified" in r for r in execs(w))


def test_every_record_passes_the_rust_ingest_and_carries_no_content():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        ts.drive(ts.gov(w, ts.make_agent(w, sc), sc), sc["prompt"], "call")
        recs = execs(w)
        out = embedded_core.handle("ingest_check", batch=recs, facts={"org": "org_default", "workspace": "ws_fin",
                                                                      "principal": "fin", "chain": ["fin"]})
        assert out.get("ok") is True and not out["refused"], out
        blob = json.dumps(recs)
        for needle in ("install guide", "Say hello"):
            assert needle not in blob


def test_a_policy_denied_tool_is_denied_and_never_started():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = ts.make_agent(w, sc)

        def revoke_once(event: BeforeToolCallEvent):
            if not getattr(revoke_once, "done", False):
                revoke_once.done = True
                w.revoke(*sc["during"]["revoke_before_execute"])

        agent.hooks.add_callback(BeforeToolCallEvent, revoke_once)
        ts.drive(ts.gov(w, agent, sc), sc["prompt"], "call")
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["denied"] and w.executed == []


@pytest.mark.parametrize("exc,phase,klass", [(ValueError("secret detail"), "failed", "validation"),
                                             (TimeoutError("slow"), "timed_out", "timeout")])
def test_an_allowed_tool_that_raises_ends_failed_or_timed_out_never_denied(exc, phase, klass):
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)

        def body(tool_use):
            raise exc

        agent = ts.make_agent(w, sc, tools=[ts.py_tool(w, "search_docs", sc, body=body)])
        try:
            ts.drive(ts.gov(w, agent, sc), sc["prompt"], "call")
        except Exception:  # noqa: BLE001
            pass
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["started", phase]
        assert tool["end"]["error_class"] == klass
        assert "secret detail" not in json.dumps(execs(w))


def test_a_hook_requested_retry_is_the_next_attempt_of_one_tool_op_at_the_tool_layer():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = ts.make_agent(w, sc)
        seen = []

        def retry_once(event: AfterToolCallEvent):
            if not seen:
                seen.append(1)
                event.retry = True

        agent.hooks.add_callback(AfterToolCallEvent, retry_once)
        ts.drive(ts.gov(w, agent, sc), sc["prompt"], "call")
        tools = by_type(w, "tool")
        assert len(tools) == 2 and w.executed == ["search_docs", "search_docs"]
        a, b = sorted((t["start"] for t in tools), key=lambda r: r["attempt"])
        assert a["op_id"] == b["op_id"] and (a["attempt"], b["attempt"]) == (0, 1)
        assert a.get("retry_layer") is None and b["retry_layer"] == "tool"
        assert all(t["end"]["phase"] == "succeeded" for t in tools)


def _sub_agent_parent(w, sc):
    sub = ts.make_agent(w, sc, name="sub")
    w.cp.bundle_body = {"workspace_name": "Finance", "tools": {**h.bundle_tools(), "exact": {
        **h.bundle_tools()["exact"], h.tool_digest(h.WORKSPACE, "sub"): {"allowed": True, "reason": "grant"}}}}
    parent = Agent(model=ts.make_model(w, "anthropic"), name="boss",
                   tools=[sub.as_tool(name="sub", description="a sub agent")], callback_handler=None)
    w.provider.script[:] = [call("call_p_1", "sub", input="go"), call("call_s_1"), text("sub done"), text("parent done")]
    govern_agent(w.rt, parent, user_token=w.person)
    return parent


def test_a_sub_agent_run_as_a_tool_hangs_under_the_tool_call_that_ran_it():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[text("x")]) as w:
        parent = _sub_agent_parent(w, sc)
        parent("go")
        agents = by_label(w, "agent")
        tools = {t["start"]["tool"]: t for t in by_type(w, "tool")}
        assert parent_of(agents["boss"]) is None
        assert parent_of(tools["sub"]) == agents["boss"]["start"]["exec_id"]
        assert parent_of(agents["sub"]) == tools["sub"]["start"]["exec_id"]
        assert parent_of(tools["search_docs"]) == agents["sub"]["start"]["exec_id"]
        assert len({r["run_id"] for r in execs(w)}) == 1


def test_an_interrupt_is_requested_then_resumed_on_the_next_invocation_and_never_verified():
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = ts.make_agent(w, sc)
        ts._approve_hook(agent)
        ts.gov(w, agent, sc)
        res = agent(sc["prompt"])
        assert res.stop_reason == "interrupt"
        (first,) = by_type(w, "agent")
        assert first["end"]["phase"] == "waiting"
        (tool,) = by_type(w, "tool")
        assert tool["all"][-1]["phase"] == "waiting"  # started, the person was asked, never ended here
        (appr,) = by_type(w, "approval")
        assert [r["phase"] for r in appr["all"]] == ["requested"] and parent_of(appr) == first["start"]["exec_id"]
        agent([{"interruptResponse": {"interruptId": res.interrupts[0].id, "response": "yes"}}])
        (appr,) = by_type(w, "approval")
        assert [r["phase"] for r in appr["all"]] == ["requested", "resumed"]
        assert not any("decision_verified" in r for r in execs(w))


def _graph(w, sc):
    from strands.multiagent import GraphBuilder
    a, b = ts.make_agent(w, sc, name="a"), ts.make_agent(w, sc, name="b")
    gb = GraphBuilder()
    gb.add_node(a, "a")
    gb.add_node(b, "b")
    gb.add_edge("a", "b")
    gb.set_entry_point("a")
    return gb.build()


@pytest.mark.parametrize("mode", ["call", "invoke_async"])
def test_a_graph_is_a_workflow_with_a_node_per_agent_and_the_agent_under_its_node(mode):
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[call("call_g_1"), text("a done"), text("b done")]) as w:
        graph = _graph(w, sc)
        govern_multi_agent(w.rt, graph, user_token=w.person)
        res = graph("go") if mode == "call" else asyncio.run(graph.invoke_async("go"))
        assert res.status.value == "completed"
        (wf,) = by_type(w, "workflow")
        nodes = by_label(w, "custom")
        agents = by_label(w, "agent")
        assert parent_of(wf) is None and wf["end"]["phase"] == "succeeded"
        assert set(nodes) == {"a", "b"} and {parent_of(n) for n in nodes.values()} == {wf["start"]["exec_id"]}
        assert parent_of(agents["a"]) == nodes["a"]["start"]["exec_id"]
        assert parent_of(agents["b"]) == nodes["b"]["start"]["exec_id"]
        (tool,) = by_type(w, "tool")
        assert parent_of(tool) == agents["a"]["start"]["exec_id"]
        assert all(n["end"]["phase"] == "succeeded" for n in [wf, *nodes.values(), *agents.values()])
        assert len({r["run_id"] for r in execs(w)}) == 1


def test_a_swarm_is_a_team_with_its_node_and_agent():
    from strands.multiagent import Swarm
    sc = SCENARIOS["plain"]
    with World(replies=[text("swarm done")]) as w:
        a, b = ts.make_agent(w, sc, name="a"), ts.make_agent(w, sc, name="b")
        swarm = Swarm([a, b])
        govern_multi_agent(w.rt, swarm)
        assert swarm("go").status.value == "completed"
        (team,) = by_type(w, "team")
        nodes = by_type(w, "custom")
        assert parent_of(team) is None and team["end"]["phase"] == "succeeded"
        assert nodes and all(parent_of(n) == team["start"]["exec_id"] for n in nodes)
        agents = by_type(w, "agent")
        assert agents and {parent_of(x) for x in agents} <= {n["start"]["exec_id"] for n in nodes}


def test_a_failed_invocation_is_never_success():
    sc = SCENARIOS["refused_model_call"]
    with World(sc) as w:
        err, _ = ts.attempt(w, sc, "call")
        assert err is not None
        (agent,) = by_type(w, "agent")
        assert agent["end"]["phase"] != "succeeded"


def test_a_second_invocation_is_a_new_run_and_a_new_root():
    sc = SCENARIOS["plain"]
    with World(sc, replies=[text("a"), text("b")]) as w:
        agent = ts.gov(w, ts.make_agent(w, sc), sc)
        agent("one")
        agent("two")
        roots = by_type(w, "agent")
        assert len(roots) == 2 and all(parent_of(r) is None for r in roots)
        assert roots[0]["start"]["run_id"] != roots[1]["start"]["run_id"]


def test_telemetry_failure_never_changes_the_run(monkeypatch):
    from context_compiler import embedded_exec as xe
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)

        def boom(*a, **k):
            raise RuntimeError("queue gone")

        monkeypatch.setattr(xe, "emit", boom)
        res = ts.drive(ts.gov(w, ts.make_agent(w, sc), sc), sc["prompt"], "call")
        assert res is not None and w.executed == ["search_docs"]


# ---- gaps closed through public hooks and the model wrapper ----

@pytest.mark.parametrize("mode", ["call", "invoke_async", "stream_async"])
def test_a_failed_invocation_ends_failed_with_the_class_of_the_error_not_incomplete(mode):
    sc = SCENARIOS["refused_model_call"]
    with World(sc) as w:
        err, _ = ts.attempt(w, sc, mode)
        assert err is not None
        (agent,) = by_type(w, "agent")
        assert agent["end"]["phase"] == "failed" and agent["end"]["error_class"] not in (None, "")
        assert all(r["phase"] != "incomplete" for r in execs(w))


def test_a_failed_structured_output_ends_failed_and_a_good_one_succeeded():
    from pydantic import BaseModel

    class Answer(BaseModel):
        x: int

    sc = SCENARIOS["refused_model_call"]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = ts.gov(w, ts.make_agent(w, sc), sc)
        with pytest.raises(Exception):
            agent.structured_output(Answer, "give x")
        (a,) = by_type(w, "agent")
        assert a["end"]["phase"] == "failed" and a["end"]["error_class"]
    sc = SCENARIOS["plain"]
    with World(sc, replies=[call("call_so_1", "Answer", x=3)]) as w:
        w.apply_setup(sc)
        agent = ts.gov(w, ts.make_agent(w, sc), sc)
        assert agent.structured_output(Answer, "give x").x == 3
        (a,) = by_type(w, "agent")
        assert a["end"]["phase"] == "succeeded"


def test_a_tool_call_cancelled_with_its_task_ends_cancelled_and_so_does_its_agent():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        from strands.types.tools import AgentTool

        t = h.TOOLS["search_docs"]

        class Slow(AgentTool):
            tool_name = t["key"]
            tool_spec = {"name": t["key"], "description": t["description"], "inputSchema": {"json": t["parameters"]}}
            tool_type = "python"

            async def stream(self, tool_use, invocation_state, **kwargs):
                await asyncio.sleep(30)
                yield  # pragma: no cover

        agent = ts.gov(w, ts.make_agent(w, sc, tools=[Slow()]), sc)

        async def go():
            task = asyncio.create_task(agent.invoke_async("go"))
            await asyncio.sleep(1.0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        asyncio.run(go())
        (tool,) = by_type(w, "tool")
        assert [r["phase"] for r in tool["all"]] == ["started", "cancelled"] and tool["end"]["error_class"] == "cancelled"
        (a,) = by_type(w, "agent")
        assert a["end"] is not None and a["end"]["phase"] == "cancelled"


def test_an_agent_cancelled_after_a_tool_ends_cancelled_and_the_tool_succeeded():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        holder = {}

        def body(tool_use):
            holder["agent"].cancel()
            return "ok"

        agent = ts.make_agent(w, sc, tools=[ts.py_tool(w, "search_docs", sc, body=body)])
        holder["agent"] = agent
        res = ts.drive(ts.gov(w, agent, sc), sc["prompt"], "call")
        assert res.stop_reason == "cancelled"
        (tool,) = by_type(w, "tool")
        assert tool["end"]["phase"] == "succeeded"
        (a,) = by_type(w, "agent")
        assert a["end"]["phase"] == "cancelled"


def test_a_tool_cancelled_by_another_hook_is_never_started_and_is_not_a_failure():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        w.apply_setup(sc)
        agent = ts.make_agent(w, sc)

        def no(event: BeforeToolCallEvent):
            event.cancel_tool = "not now"

        agent.hooks.add_callback(BeforeToolCallEvent, no)
        ts.drive(ts.gov(w, agent, sc), sc["prompt"], "call")
        assert w.executed == []
        assert not any(r["type"] == "tool" and r["phase"] in ("started", "succeeded") for r in execs(w))
        (a,) = by_type(w, "agent")
        assert a["end"]["phase"] == "succeeded"


def test_a_graph_edge_is_a_link_from_the_dependent_node_to_the_node_it_waited_for():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[call("call_g_1"), text("a done"), text("b done")]) as w:
        graph = _graph(w, sc)
        govern_multi_agent(w.rt, graph, user_token=w.person)
        graph("go")
        nodes = by_label(w, "custom")
        assert nodes["a"]["start"].get("links") is None
        assert nodes["b"]["start"]["links"] == [nodes["a"]["start"]["exec_id"]]
        assert parent_of(nodes["b"]) == by_type(w, "workflow")[0]["start"]["exec_id"]  # still a sibling, not a child
        out = embedded_core.handle("ingest_check", batch=execs(w), facts={"org": "org_default", "workspace": "ws_fin",
                                                                          "principal": "fin", "chain": ["fin"]})
        assert out.get("ok") is True and not out["refused"], out


def test_a_swarm_handoff_is_a_link_from_the_receiving_node_to_the_node_that_handed_over():
    from strands.multiagent import Swarm
    sc = SCENARIOS["plain"]
    handoff = call("call_h_1", "handoff_to_agent", agent_name="b", message="over to you")
    with World(replies=[handoff, text("b finished")]) as w:
        a, b = ts.make_agent(w, sc, name="a"), ts.make_agent(w, sc, name="b")
        swarm = Swarm([a, b])
        govern_multi_agent(w.rt, swarm)
        assert swarm("go").status.value == "completed"
        nodes = by_label(w, "custom")
        assert set(nodes) >= {"a", "b"}
        assert nodes["a"]["start"].get("links") is None
        assert nodes["b"]["start"]["links"] == [nodes["a"]["start"]["exec_id"]]
        (team,) = by_type(w, "team")
        assert parent_of(nodes["b"]) == team["start"]["exec_id"]
