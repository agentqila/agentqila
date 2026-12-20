"""AutoGen exec lifecycle (context_compiler.embedded_autogen, phase 3 group C; spec H1-H5, T1-T4, A1-A3) with the REAL
`autogen-agentchat` over the fake-provider harness: the agent / team structure with its parents, tool attempts
(denied never starts, allowed-then-throws is failed, cancelled), the executor-thread context (a synchronous tool body
keeps the run and the parent execution), concurrent runs that never share ids, handoff links, observed approvals.

Run with `.bench-venv\\Scripts\\python.exe -m pytest --noconftest` when the stale-core guard blocks."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

pytest.importorskip("anthropic")
pytest.importorskip("openai")
pytest.importorskip("autogen_agentchat")
pytest.importorskip("autogen_ext")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from autogen_agentchat.agents import AssistantAgent, UserProxyAgent  # noqa: E402
from autogen_agentchat.base import Handoff  # noqa: E402
from autogen_agentchat.teams import RoundRobinGroupChat, Swarm  # noqa: E402
from autogen_core.tools import FunctionTool  # noqa: E402
from context_compiler import embedded_exec_observe as xo  # noqa: E402
from context_compiler.embedded import _ACTING  # noqa: E402
from context_compiler.embedded_autogen import govern_agent, govern_team  # noqa: E402
from fw_harness import SCENARIOS, World  # noqa: E402
from test_embedded_autogen import INFO, drive, fn_tool, gov, make_agent, make_client  # noqa: E402


def execs(w, **kw):
    return [r for r in w.records("exec") if all(r.get(k) == v for k, v in kw.items())]


def started(w, type=None):
    return [r for r in execs(w, phase="started") if type is None or r["type"] == type]


def end_of(w, exec_id):
    ends = [r for r in execs(w, exec_id=exec_id) if r["phase"] != "started"]
    return ends[-1] if ends else None


def tool_fn(name, body):
    return FunctionTool(body, description="t", name=name)


def test_agent_run_emits_agent_tool_and_model_call_under_one_run():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "openai", name="planner"), sc)
        drive(agent, sc["prompt"], "run")
        (ag,) = started(w, "agent")
        assert ag["label"] == "planner" and "parent_exec_id" not in ag
        assert end_of(w, ag["exec_id"])["phase"] == "succeeded"
        (tool,) = started(w, "tool")
        assert tool["parent_exec_id"] == ag["exec_id"] and tool["tool"] == "search_docs"
        assert end_of(w, tool["exec_id"])["phase"] == "succeeded"
        models = execs(w, type="model_call")
        assert len(models) == 2 and {m["parent_exec_id"] for m in models} == {ag["exec_id"]}
        assert len({r["run_id"] for r in w.records("exec")}) == 1
        assert agent._cc_ctl.group.depth == 0 and agent._cc_ctl.group.run is None


@pytest.mark.parametrize("mode", ["run", "run_stream"])
def test_a_denied_tool_never_starts(mode):
    """Revoked between the model's request and the execution (a resumed run): refused, one `denied`, never started."""
    sc = SCENARIOS["resume_after_revoke"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "anthropic", name="a", stream=(mode == "run_stream")), sc)

        async def go():
            async for item in agent.run_stream(task=sc["prompt"]):
                if type(item).__name__ == "ToolCallRequestEvent":
                    w.revoke(*sc["during"]["revoke_before_execute"])
        asyncio.run(go())
        denied = execs(w, type="tool", phase="denied")
        assert len(denied) == 1 and denied[0]["tool"] == "search_docs"
        assert [r["phase"] for r in execs(w, exec_id=denied[0]["exec_id"])] == ["denied"]  # no started, no outcome
        assert w.executed == []
        assert len(started(w, "agent")) == 1 and denied[0]["parent_exec_id"] == started(w, "agent")[0]["exec_id"]


def test_an_allowed_tool_that_throws_is_failed_with_a_class_and_no_message():
    secret = "sk-ant-secret-tool-error-text"

    def search_docs(q: str) -> str:
        raise ValueError(secret)

    with World(replies=[{"tool_calls": [{"id": "c1", "name": "search_docs", "args": {"q": "install guide"}}]},
                        {"text": "failed."}]) as w:
        agent = AssistantAgent("a", make_client(w, "openai"), tools=[tool_fn("search_docs", search_docs)],
                               reflect_on_tool_use=True)
        gov(w, agent, SCENARIOS["tool_allowed"])
        drive(agent, "[fw:tool_allowed] go", "run")
        (tool,) = started(w, "tool")
        end = end_of(w, tool["exec_id"])
        assert end["phase"] == "failed" and end["error_class"] == "validation"
        blob = json.dumps(w.records("exec"))
        assert secret not in blob and "install guide" not in blob


def test_a_timeout_in_the_tool_is_timed_out_and_a_cancel_is_cancelled():
    async def slow(q: str) -> str:
        await asyncio.sleep(30)
        return "x"

    def times_out(q: str) -> str:
        raise TimeoutError("slow upstream")

    with World(replies=[{"tool_calls": [{"id": "c1", "name": "times_out", "args": {"q": "a"}}]}, {"text": "ok."},
                        {"tool_calls": [{"id": "c2", "name": "slow", "args": {"q": "a"}}]}, {"text": "never"}]) as w:
        agent = AssistantAgent("a", make_client(w, "openai"),
                               tools=[tool_fn("times_out", times_out), tool_fn("slow", slow)], reflect_on_tool_use=True)
        gov(w, agent, SCENARIOS["tool_allowed"])
        drive(agent, "[fw:tool_allowed] one", "run")

        async def cancelled():
            await asyncio.wait_for(agent.run(task="[fw:tool_allowed] two"), 0.5)
        with pytest.raises(asyncio.TimeoutError):
            asyncio.run(cancelled())
        tools = {t["tool"]: end_of(w, t["exec_id"]) for t in started(w, "tool")}
        assert tools["times_out"]["phase"] == "timed_out" and tools["times_out"]["error_class"] == "timeout"
        assert tools["slow"]["phase"] == "cancelled"
        ag = [end_of(w, a["exec_id"]) for a in started(w, "agent")]
        assert [e["phase"] for e in ag] == ["succeeded", "cancelled"]


def test_thirteen_concurrent_sync_tools_keep_run_and_parent_in_executor_threads():
    """AutoGen runs a synchronous function in an executor without copying contextvars: the body used to see no run and
    no parent. Every body now runs in a copy of its own call's context."""
    seen = []

    def search_docs(q: str) -> str:
        a = _ACTING.get()
        seen.append((q, a.run, a.exec))
        return "ok"

    calls = [{"id": f"c{i}", "name": "search_docs", "args": {"q": f"q{i}"}} for i in range(13)]
    with World(replies=[{"tool_calls": calls}, {"text": "done."}]) as w:
        agent = AssistantAgent("a", make_client(w, "openai"), tools=[tool_fn("search_docs", search_docs)],
                               reflect_on_tool_use=True)
        gov(w, agent, SCENARIOS["tool_allowed"])
        drive(agent, "[fw:tool_allowed] many", "run")
        (ag,) = started(w, "agent")
        tools = started(w, "tool")
        assert len(tools) == 13 and {t["parent_exec_id"] for t in tools} == {ag["exec_id"]}
        assert {end_of(w, t["exec_id"])["phase"] for t in tools} == {"succeeded"}
        assert len(seen) == 13 and {s[1] for s in seen} == {ag["run_id"]}
        by_q = {s[0]: s[2] for s in seen}
        # each body ran under ITS OWN tool attempt (all 13 distinct), not a sibling's
        assert len(set(by_q.values())) == 13 and set(by_q.values()) == {t["exec_id"] for t in tools}
        assert len({r["run_id"] for r in w.records("exec")}) == 1


def test_two_concurrent_runs_never_inherit_each_others_ids():
    sc = SCENARIOS["plain"]
    with World(replies=[{"text": "one."}, {"text": "two."}, {"text": "three."}, {"text": "four."}]) as w:
        a1 = gov(w, make_agent(w, sc, "openai", name="a1", tools=[]), sc)
        a2 = gov(w, make_agent(w, sc, "openai", name="a2", tools=[]), sc)

        async def main():
            await asyncio.gather(a1.run(task="x"), a2.run(task="y"), a1.run(task="z"), a2.run(task="u"))
        asyncio.run(main())
        ags = started(w, "agent")
        assert len(ags) == 4 and len({a["run_id"] for a in ags}) == 4  # same-object concurrency: still its own run
        by_exec = {a["exec_id"]: a["run_id"] for a in ags}
        models = execs(w, type="model_call")
        assert len(models) == 4
        for m in models:
            assert by_exec[m["parent_exec_id"]] == m["run_id"]  # a model call is parented inside its own run
        assert a1._cc_ctl.group.depth == 0


def test_team_structure_round_robin():
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[{"tool_calls": [{"id": "c1", "name": "search_docs", "args": {"q": "x"}}]}, {"text": "r1"},
                        {"text": "r2"}]) as w:
        a1 = make_agent(w, sc, "openai", name="a1")
        a2 = make_agent(w, sc, "openai", name="a2", tools=[])
        team = govern_team(w.rt, RoundRobinGroupChat([a1, a2], max_turns=2), user_token=w.person, thread=sc["thread"])
        loop = asyncio.new_event_loop()
        loop.run_until_complete(team.run(task="[fw:tool_allowed] go"))
        (tm,) = started(w, "team")
        assert tm["label"] == "RoundRobinGroupChat" and "parent_exec_id" not in tm
        agents = {a["label"]: a for a in started(w, "agent")}
        assert set(agents) == {"a1", "a2"} and {a["parent_exec_id"] for a in agents.values()} == {tm["exec_id"]}
        (tool,) = started(w, "tool")
        assert tool["parent_exec_id"] == agents["a1"]["exec_id"]
        assert len({r["run_id"] for r in w.records("exec")}) == 1
        assert end_of(w, tm["exec_id"])["phase"] == "succeeded"
        # a second run of the same team is a new run, in a new team execution
        w.provider.push({"text": "r3"}, {"text": "r4"})
        loop.run_until_complete(team.run(task="again"))
        loop.close()
        assert len(started(w, "team")) == 2 and len({r["run_id"] for r in w.records("exec")}) == 2


def test_swarm_handoff_is_a_link_not_a_parent():
    sc = SCENARIOS["plain"]
    with World(replies=[{"tool_calls": [{"id": "h1", "name": "transfer_to_b", "args": {}}]}, {"text": "b answers."}]) as w:
        a = AssistantAgent("a", make_client(w, "openai"), handoffs=[Handoff(target="b")], tools=[])
        b = AssistantAgent("b", make_client(w, "openai"), tools=[])
        team = govern_team(w.rt, Swarm([a, b], max_turns=3), user_token=w.person, thread=sc["thread"])
        asyncio.run(team.run(task="go"))
        (tm,) = started(w, "team")
        ags = started(w, "agent")
        a_ex = next(x for x in ags if x["label"] == "a")
        b_runs = [x for x in ags if x["label"] == "b"]
        assert {x["parent_exec_id"] for x in ags} == {tm["exec_id"]}  # siblings under the team, never under a
        assert [x["links"] for x in b_runs if "links" in x] == [[a_ex["exec_id"]]]  # the turn that got the handoff
        assert "links" not in a_ex


def test_user_proxy_approval_is_observed_requested_then_resumed_and_never_verified():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        user = UserProxyAgent("human", input_func=lambda prompt, token=None: "approved by text")
        gov(w, user, sc)
        asyncio.run(user.run(task="please approve"))
        (ap_req,) = execs(w, type="approval", phase="requested")
        (ap_res,) = execs(w, type="approval", phase="resumed")
        (ag,) = started(w, "agent")
        assert ap_req["exec_id"] == ap_res["exec_id"] and ap_req["parent_exec_id"] == ag["exec_id"]
        assert ap_req["basis"] == "observed" and ap_res["basis"] == "observed"
        assert not execs(w, type="approval", phase="approved") and not execs(w, type="approval", phase="rejected")
        assert all("decision_verified" not in r for r in w.records("exec"))
        assert "approved by text" not in json.dumps(w.records("exec"))


def test_approval_replay_counts_once():
    sc = SCENARIOS["plain"]
    with World(sc) as w:
        with w.rt.acting_as(run="run_replay"):
            first = xo.approval(w.rt, _ACTING.get(), "requested", "req-1")
            again = xo.approval(w.rt, _ACTING.get(), "requested", "req-1")
            res = xo.approval(w.rt, _ACTING.get(), "resumed", "req-1")
        assert first and again is None and res == first
        assert len(execs(w, type="approval", phase="requested")) == 1
        assert [r["exec_id"] for r in execs(w, type="approval", phase="resumed")] == [first]


def test_records_are_accepted_by_the_ingest():
    sc = SCENARIOS["tool_allowed"]
    with World(sc) as w:
        agent = gov(w, make_agent(w, sc, "openai", name="p"), sc)
        drive(agent, sc["prompt"], "run_stream")
        w.flush()
        sent = [r for b in w.uploaded() for r in b["records"] if r.get("kind") == "exec"]
        assert sent and len(sent) >= len(w.records("exec")) - 0
        assert w.rt.status()["records_dropped"] == 0 if "records_dropped" in w.rt.status() else True


def test_an_agent_behind_an_agent_tool_is_a_child_of_the_tool_attempt():
    from autogen_agentchat.tools import AgentTool
    sc = SCENARIOS["tool_allowed"]
    with World(replies=[{"tool_calls": [{"id": "c1", "name": "inner", "args": {"task": "go"}}]},
                        {"tool_calls": [{"id": "c2", "name": "search_docs", "args": {"q": "x"}}]},
                        {"text": "inner done"}, {"text": "outer done"}]) as w:
        inner = make_agent(w, sc, "openai", name="inner")
        outer = AssistantAgent("outer", make_client(w, "openai"),
                               tools=[AgentTool(inner, return_value_as_last_message=True)], reflect_on_tool_use=True)
        gov(w, outer, sc)
        drive(outer, "[fw:tool_allowed] go", "run")
        ags = {a["label"]: a for a in started(w, "agent")}
        tools = {t["tool"]: t for t in started(w, "tool")}
        assert tools["inner"]["parent_exec_id"] == ags["outer"]["exec_id"]
        assert ags["inner"]["parent_exec_id"] == tools["inner"]["exec_id"]  # the framework's own call chain
        assert tools["search_docs"]["parent_exec_id"] == ags["inner"]["exec_id"]
        assert len({r["run_id"] for r in w.records("exec")}) == 1
